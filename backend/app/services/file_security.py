"""
Multi-layer security verification for downloaded and uploaded media files.

Pure Core:
  - `is_dangerous_filename`: blocks executable/script/installer/archive filenames.
  - `inspect_http_headers`: validates Content-Type and Content-Disposition before streaming.
  - `inspect_header_bytes`: rejects disguised binaries/scripts/archives and enforces a
    strict media-container signature allowlist on the first streamed chunk.
  - `inspect_mp4_file`: verifies ISO-BMFF box boundaries (blocking trailing polyglots
    and crafted atom lengths) and scans non-media metadata/padding boxes for payloads.

Effectful Shell:
  - `scan_file_for_threats`: combines header/container checks, SHA-256 hashing, and
    optional ClamAV (`clamdscan`/`clamscan`) scanning controlled via `Settings`.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlparse

from app.config import get_settings

logger = logging.getLogger("FileSecurity")

_HEADER_PROBE_BYTES = 4096
_TAIL_PROBE_BYTES = 65_536
_MAX_METADATA_SCAN_BYTES = 2 * 1024 * 1024  # Cap RAM per metadata/free MP4 box
_MAX_MP4_BOXES = 4096

_DANGEROUS_EXTENSIONS = frozenset({
    ".exe", ".dll", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".psd1",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".scr", ".pif",
    ".msi", ".msp", ".hta", ".cpl", ".lnk", ".inf", ".reg", ".sh",
    ".bash", ".zsh", ".command", ".dmg", ".pkg", ".app", ".deb",
    ".rpm", ".apk", ".jar", ".war", ".ear", ".iso", ".img", ".vhd",
    ".vhdx", ".html", ".htm", ".xhtml", ".svg", ".php", ".py", ".rb",
    ".pl", ".cgi", ".sys", ".drv", ".ocx", ".gadget",
})

_BLOCKED_CONTENT_TYPES = frozenset({
    "application/x-msdownload",
    "application/x-dosexec",
    "application/x-msdos-program",
    "application/vnd.microsoft.portable-executable",
    "application/x-executable",
    "application/x-sharedlib",
    "application/x-elf",
    "application/x-mach-binary",
    "application/x-sh",
    "application/x-shellscript",
    "text/x-shellscript",
    "text/x-python",
    "application/javascript",
    "text/javascript",
    "text/html",
    "application/xhtml+xml",
    "image/svg+xml",
    "application/x-apple-diskimage",
    "application/x-pkg",
    "application/java-archive",
    "application/vnd.android.package-archive",
    "application/zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/x-7z-compressed",
    "application/gzip",
    "application/x-tar",
    "application/pdf",
})

_THREAT_HEADER_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"MZ", "pe_executable", "Windows PE/MZ executable signature detected"),
    (b"\x7fELF", "elf_binary", "Linux ELF executable binary detected"),
    (b"\xfe\xed\xfa\xce", "macho_binary", "Mach-O 32-bit executable detected"),
    (b"\xfe\xed\xfa\xcf", "macho_binary", "Mach-O 64-bit executable detected"),
    (b"\xce\xfa\xed\xfe", "macho_binary", "Mach-O 32-bit LE executable detected"),
    (b"\xcf\xfa\xed\xfe", "macho_binary", "Mach-O 64-bit LE executable detected"),
    (b"\xca\xfe\xba\xbe", "macho_or_class", "Mach-O Fat / Java class binary detected"),
    (b"xar!", "xar_pkg", "XAR/macOS .pkg installer signature detected"),
    (b"L\x00\x00\x00\x01\x14\x02\x00", "lnk_shortcut", "Windows .lnk shortcut payload detected"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "ole_installer", "OLE/MSI installer container detected"),
    (b"PK\x03\x04", "zip_archive", "ZIP/JAR/APK archive detected"),
    (b"PK\x05\x06", "zip_archive", "Empty ZIP archive detected"),
    (b"Rar!\x1a\x07", "rar_archive", "RAR archive detected"),
    (b"7z\xbc\xaf\x27\x1c", "7z_archive", "7z archive detected"),
    (b"\x1f\x8b\x08", "gzip_archive", "GZIP archive detected"),
    (b"BZh", "bzip2_archive", "BZIP2 archive detected"),
    (b"MSCF", "cab_archive", "Microsoft CAB installer detected"),
    (b"%PDF-", "pdf_document", "PDF document detected where media was expected"),
)

_SCRIPT_PREFIXES: tuple[bytes, ...] = (
    b"#!",
    b"<!doctype",
    b"<html",
    b"<script",
    b"<?php",
    b"<svg",
    b"@echo off",
)

# Embedded payload signatures checked inside trailing bytes & non-mdat MP4 atoms
_EMBEDDED_PAYLOAD_MARKERS: tuple[tuple[bytes, str], ...] = (
    (b"MZ\x90\x00", "Embedded Windows PE header inside container"),
    (b"\x7fELF", "Embedded ELF binary inside container"),
    (b"\xcf\xfa\xed\xfe", "Embedded Mach-O binary inside container"),
    (b"PK\x03\x04", "Embedded ZIP/JAR polyglot archive inside container"),
    (b"xar!", "Embedded macOS .pkg/XAR installer inside container"),
    (b"<script", "Embedded <script> payload inside container"),
    (b"powershell ", "Embedded PowerShell command inside container"),
    (b"cmd.exe /", "Embedded cmd.exe command inside container"),
)

_NON_MEDIA_MP4_BOXES = frozenset({b"free", b"skip", b"uuid", b"udta", b"meta"})


@dataclass(frozen=True)
class SecurityScanResult:
    """Immutable outcome of scanning a file or stream header for threats."""
    safe: bool
    reason: str
    detected_type: str
    engine: str
    sha256: str | None = None


def _parse_content_disposition_filename(header: str) -> str:
    """Extract filename from a Content-Disposition header safely."""
    if not header:
        return ""
    msg = Message()
    msg["Content-Disposition"] = header
    return str(msg.get_filename() or "").strip()


def is_dangerous_filename(name: str) -> str | None:
    """Return a rejection reason if `name` has an executable/script/installer extension."""
    cleaned = (name or "").strip().lower().split("?", 1)[0].split("#", 1)[0]
    if not cleaned:
        return None
    suffix = Path(cleaned).suffix
    if suffix in _DANGEROUS_EXTENSIONS:
        return f"Blocked dangerous file extension {suffix!r}"
    # Reject disguised double extensions such as `clip.mp4.lnk` (even if truncated)
    for part in Path(cleaned).suffixes:
        if part in {".exe", ".dll", ".scr", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".hta", ".pkg", ".dmg", ".lnk"}:
            return f"Blocked disguised dangerous extension {part!r}"
    return None


def inspect_http_headers(
    url: str,
    content_type: str = "",
    content_disposition: str = "",
) -> SecurityScanResult:
    """Validate response MIME type and filename headers before buffering media bytes."""
    ct_base = (content_type or "").split(";", 1)[0].strip().lower()
    if ct_base in _BLOCKED_CONTENT_TYPES:
        return SecurityScanResult(
            safe=False,
            reason=f"Blocked unsafe Content-Type {ct_base!r}",
            detected_type=ct_base,
            engine="http_headers",
        )

    cd_name = _parse_content_disposition_filename(content_disposition)
    if cd_name:
        bad = is_dangerous_filename(cd_name)
        if bad:
            return SecurityScanResult(
                safe=False,
                reason=f"{bad} in Content-Disposition ({cd_name!r})",
                detected_type="blocked_extension",
                engine="http_headers",
            )

    url_path = urlparse(url or "").path.rstrip("/")
    bad_url = is_dangerous_filename(os.path.basename(url_path))
    if bad_url:
        return SecurityScanResult(
            safe=False,
            reason=f"{bad_url} in URL path",
            detected_type="blocked_extension",
            engine="http_headers",
        )

    return SecurityScanResult(safe=True, reason="clean", detected_type="http_stream", engine="http_headers")


def _detect_media_container(header: bytes) -> str | None:
    """Identify legitimate video/audio magic bytes, or return None if unrecognized."""
    n = len(header)
    if n >= 12 and header[4:8] == b"ftyp":
        return "mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm_mkv"
    if header.startswith(b"FLV\x01"):
        return "flv"
    if header.startswith(b"OggS"):
        return "ogg"
    if n >= 12 and header.startswith(b"RIFF") and header[8:12] in (b"AVI ", b"WAVE"):
        return "riff_media"
    if n >= 192 and header[0] == 0x47 and header[188] == 0x47:
        return "mpegts"
    if n >= 4 and header[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "mpegps"
    if header.startswith(b"ID3") or (n >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
        return "mpeg_audio"
    if header.startswith(b"fLaC"):
        return "flac"
    return None


def inspect_header_bytes(header: bytes, *, allow_media_only: bool = True) -> SecurityScanResult:
    """
    Inspect the leading bytes of a stream or file.
    Blocks all known binary executables, installers, archives, and scripts,
    and requires an authentic media signature when `allow_media_only=True`.
    """
    if not header:
        return SecurityScanResult(safe=False, reason="Empty file payload", detected_type="empty", engine="header_magic")

    for sig, kind, msg in _THREAT_HEADER_SIGNATURES:
        if header.startswith(sig):
            return SecurityScanResult(safe=False, reason=msg, detected_type=kind, engine="header_magic")

    head_low = header[:512].lstrip().lower()
    for prefix in _SCRIPT_PREFIXES:
        if head_low.startswith(prefix):
            return SecurityScanResult(
                safe=False,
                reason=f"Script or markup payload detected ({prefix.decode(errors='ignore')})",
                detected_type="script_or_html",
                engine="header_magic",
            )

    media_kind = _detect_media_container(header)
    if media_kind:
        return SecurityScanResult(safe=True, reason="clean", detected_type=media_kind, engine="header_magic")

    if allow_media_only:
        return SecurityScanResult(
            safe=False,
            reason="File header does not match any supported audio/video container",
            detected_type="unknown",
            engine="header_magic",
        )
    return SecurityScanResult(safe=True, reason="clean", detected_type="non_threat", engine="header_magic")


def _scan_bytes_for_embedded_payload(buf: bytes) -> str | None:
    """Return threat message if active script/binary signatures appear inside buffer."""
    lower = buf.lower()
    for marker, reason in _EMBEDDED_PAYLOAD_MARKERS:
        haystack = lower if marker.islower() or b" " in marker or marker.startswith(b"<") else buf
        if marker in haystack:
            return reason
    return None


def inspect_mp4_file(file_obj: BinaryIO, file_size: int) -> SecurityScanResult:
    """
    Verify ISO-BMFF top-level boxes align cleanly to EOF with no hidden trailing
    payloads and scan non-media metadata/padding atoms for embedded threats.
    """
    offset = 0
    saw_ftyp = False
    saw_movie = False
    box_count = 0

    while offset < file_size and box_count < _MAX_MP4_BOXES:
        if file_size - offset < 8:
            return SecurityScanResult(
                safe=False,
                reason=f"Truncated trailing bytes ({file_size - offset}B) after MP4 box structure",
                detected_type="mp4_polyglot",
                engine="mp4_box",
            )
        file_obj.seek(offset)
        raw_hdr = file_obj.read(8)
        size32, box_type = struct.unpack(">I4s", raw_hdr)
        if not re.fullmatch(rb"[a-zA-Z0-9 _\-]{4}", box_type):
            return SecurityScanResult(
                safe=False,
                reason=f"Non-standard or corrupted MP4 atom header {box_type!r} at offset {offset}",
                detected_type="mp4_corrupt",
                engine="mp4_box",
            )
        hdr_len = 8
        box_size = size32
        if size32 == 1:
            if file_size - offset < 16:
                return SecurityScanResult(
                    safe=False,
                    reason="Truncated 64-bit MP4 box header",
                    detected_type="mp4_corrupt",
                    engine="mp4_box",
                )
            box_size = struct.unpack(">Q", file_obj.read(8))[0]
            hdr_len = 16
        elif size32 == 0:
            box_size = file_size - offset

        if box_size < hdr_len or offset + box_size > file_size:
            return SecurityScanResult(
                safe=False,
                reason=f"Invalid MP4 box length {box_size} for {box_type!r} at offset {offset}",
                detected_type="mp4_corrupt",
                engine="mp4_box",
            )

        if box_type == b"ftyp":
            saw_ftyp = True
        elif box_type in (b"moov", b"moof"):
            saw_movie = True

        if box_type in _NON_MEDIA_MP4_BOXES:
            payload_len = min(box_size - hdr_len, _MAX_METADATA_SCAN_BYTES)
            if payload_len > 0:
                payload = file_obj.read(payload_len)
                hit = _scan_bytes_for_embedded_payload(payload)
                if hit:
                    return SecurityScanResult(
                        safe=False,
                        reason=f"{hit} (box {box_type.decode(errors='ignore')!r})",
                        detected_type="mp4_polyglot",
                        engine="mp4_box",
                    )

        offset += box_size
        box_count += 1

    if not saw_ftyp or not saw_movie:
        return SecurityScanResult(
            safe=False,
            reason="Missing required MP4 ftyp/moov structure",
            detected_type="mp4_incomplete",
            engine="mp4_box",
        )

    return SecurityScanResult(safe=True, reason="clean", detected_type="mp4", engine="mp4_box")


def _compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1_048_576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _scan_with_clamav(path: Path, mode: str) -> SecurityScanResult | None:
    """Run ClamAV CLI (`clamdscan` or `clamscan`) when configured and present."""
    normalized = (mode or "auto").lower().strip()
    if normalized == "off":
        return None
    exe = shutil.which("clamdscan") or shutil.which("clamscan")
    if not exe:
        if normalized == "required":
            return SecurityScanResult(
                safe=False,
                reason="CLAMAV_MODE=required but clamdscan/clamscan is not installed",
                detected_type="scanner_missing",
                engine="clamav",
            )
        return None

    try:
        proc = subprocess.run(
            [exe, "--no-summary", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode == 0:
            return SecurityScanResult(safe=True, reason="clean", detected_type="clamav_clean", engine="clamav")
        if proc.returncode == 1:
            sig = (proc.stdout or proc.stderr or "Malware detected").strip()
            return SecurityScanResult(
                safe=False,
                reason=f"ClamAV threat detected: {sig}",
                detected_type="clamav_malware",
                engine="clamav",
            )
        logger.warning(f"[FileSecurity] ClamAV returned exit code {proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
        if normalized == "required":
            return SecurityScanResult(
                safe=False,
                reason=f"ClamAV scan error (rc={proc.returncode})",
                detected_type="clamav_error",
                engine="clamav",
            )
    except Exception as exc:
        logger.warning(f"[FileSecurity] ClamAV execution failed: {exc}")
        if normalized == "required":
            return SecurityScanResult(
                safe=False,
                reason=f"ClamAV execution error: {exc}",
                detected_type="clamav_error",
                engine="clamav",
            )
    return None


def scan_file_for_threats(
    path: str | Path,
    *,
    expected_kind: str = "media",
    run_av: bool = True,
) -> SecurityScanResult:
    """
    Run full security verification on a file on disk:
      1. Filename extension check
      2. Header magic-byte + strict container check
      3. Structural container / polyglot check (MP4 boxes + trailing bytes)
      4. Optional ClamAV CLI scan
    """
    settings = get_settings()
    if not getattr(settings, "malware_scan_enabled", True):
        return SecurityScanResult(safe=True, reason="disabled", detected_type="skipped", engine="disabled")

    file_path = Path(path)
    if not file_path.is_file():
        return SecurityScanResult(
            safe=False,
            reason=f"File does not exist: {file_path}",
            detected_type="missing",
            engine="file_security",
        )

    ext_err = is_dangerous_filename(file_path.name)
    if ext_err:
        return SecurityScanResult(safe=False, reason=ext_err, detected_type="blocked_extension", engine="file_security")

    file_size = file_path.stat().st_size
    allow_media_only = expected_kind == "media"
    with file_path.open("rb") as fh:
        header = fh.read(_HEADER_PROBE_BYTES)
        header_res = inspect_header_bytes(header, allow_media_only=allow_media_only)
        if not header_res.safe:
            return SecurityScanResult(
                safe=False,
                reason=header_res.reason,
                detected_type=header_res.detected_type,
                engine=header_res.engine,
                sha256=_compute_sha256(file_path),
            )

        if header_res.detected_type == "mp4":
            mp4_res = inspect_mp4_file(fh, file_size)
            if not mp4_res.safe:
                return SecurityScanResult(
                    safe=False,
                    reason=mp4_res.reason,
                    detected_type=mp4_res.detected_type,
                    engine=mp4_res.engine,
                    sha256=_compute_sha256(file_path),
                )
        else:
            # Check trailing bytes of WebM / TS / generic media for appended polyglot archives/binaries
            tail_start = max(_HEADER_PROBE_BYTES, file_size - _TAIL_PROBE_BYTES)
            if tail_start < file_size:
                fh.seek(tail_start)
                tail_bytes = fh.read(_TAIL_PROBE_BYTES)
                hit = _scan_bytes_for_embedded_payload(tail_bytes)
                if hit:
                    return SecurityScanResult(
                        safe=False,
                        reason=f"{hit} (trailing bytes)",
                        detected_type="polyglot_trailer",
                        engine="trailer_scan",
                        sha256=_compute_sha256(file_path),
                    )

    sha256 = _compute_sha256(file_path)
    if run_av:
        av_res = _scan_with_clamav(file_path, getattr(settings, "clamav_mode", "auto"))
        if av_res and not av_res.safe:
            return SecurityScanResult(
                safe=False,
                reason=av_res.reason,
                detected_type=av_res.detected_type,
                engine=av_res.engine,
                sha256=sha256,
            )

    return SecurityScanResult(
        safe=True,
        reason="clean",
        detected_type=header_res.detected_type,
        engine="file_security",
        sha256=sha256,
    )


def preflight_requests_media_stream(
    resp,
    chunk_size: int = 65_536,
) -> tuple[bytes, object]:
    """
    Validate an open streaming `requests.Response` before writing/forwarding bytes.
    Checks Content-Type/Content-Disposition headers and the leading magic bytes.
    Returns `(first_bytes, remaining_chunk_iterator)` or raises `ValueError`.
    """
    hdr_scan = inspect_http_headers(
        str(getattr(resp, "url", "")),
        resp.headers.get("content-type", ""),
        resp.headers.get("content-disposition", ""),
    )
    if not hdr_scan.safe:
        raise ValueError(hdr_scan.reason)

    chunk_iter = resp.iter_content(chunk_size=chunk_size)
    probe_buf = bytearray()
    for chunk in chunk_iter:
        if not chunk:
            continue
        probe_buf.extend(chunk)
        if len(probe_buf) >= 12:
            break

    magic = inspect_header_bytes(bytes(probe_buf[:512]), allow_media_only=True)
    if not magic.safe:
        raise ValueError(magic.reason)
    return bytes(probe_buf), chunk_iter


def remove_unsafe_file(path: str | Path, scan: SecurityScanResult) -> None:
    """Delete a flagged file from disk immediately and log a structured security alert."""
    file_path = Path(path)
    logger.warning(
        f"[Security] Rejected & deleted unsafe file {file_path.name}: "
        f"{scan.reason} (type={scan.detected_type}, engine={scan.engine}, sha256={scan.sha256})"
    )
    try:
        if file_path.exists():
            file_path.unlink()
    except OSError as exc:
        logger.warning(f"[Security] Could not delete unsafe file {file_path}: {exc}")
