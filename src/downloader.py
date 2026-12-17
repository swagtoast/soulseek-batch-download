"""Sockseek download runner supporting playlists, single tracks, full-album fallback, and FLAC->AIFF."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata

from config import PipelineConfig, normalize_convert_format
from converter import convert_downloaded_flacs
from i18n import t
from models import CollectionExport, Track
from tagger import tag_downloaded_files


AUDIO_EXTENSIONS = {".flac", ".mp3", ".aiff", ".aif", ".wav", ".m4a", ".ogg", ".opus", ".alac"}
MISSING_TRACKS_REPORT_NAME = "BRANI_MANCANTI.txt"
PROTECTED_REPORT_NAMES = {"brani_mancanti.txt", "missing_tracks.txt"}


def write_tracks_csv(export: CollectionExport, csv_path: Path, include_length: bool | None = None) -> Path:
    """Write tracks in RFC 4180 CSV format compatible with Sockseek."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if include_length is None:
        include_length = any(t.duration_sec is not None and t.duration_sec > 0 for t in export.tracks)

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        if include_length:
            writer.writerow(["Artist", "Title", "Album", "Length"])
        else:
            writer.writerow(["Artist", "Title", "Album"])

        for track in export.tracks:
            row = [track.artist, track.title, track.album]
            if include_length:
                row.append(str(track.duration_sec) if track.duration_sec and track.duration_sec > 0 else "")
            writer.writerow(row)
    return csv_path


def _norm_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", ascii_only).strip()


def _match_score(track: Track, file_stem_norm: str) -> float:
    title_norm = _norm_text(track.title)
    if not title_norm or not file_stem_norm:
        return 0.0
    if title_norm in file_stem_norm:
        return 1.0
    t_tokens = [tok for tok in title_norm.split() if len(tok) >= 2 or tok.isdigit()]
    if not t_tokens:
        t_tokens = title_norm.split()
    f_tokens = set(file_stem_norm.split())
    if not t_tokens or not f_tokens:
        return 0.0
    hits = sum(1 for tok in t_tokens if tok in f_tokens)
    return hits / len(t_tokens)


def find_missing_tracks(expected_tracks: list[Track], downloaded_audio: list[Path]) -> list[Track]:
    """Identify which expected tracks are still missing among downloaded audio files (1-to-1 greedy match)."""
    if not expected_tracks:
        return []
    if not downloaded_audio:
        return list(expected_tracks)

    file_norms = [_norm_text(p.stem) for p in downloaded_audio]
    used_files: set[int] = set()
    missing: list[Track] = []

    for track in expected_tracks:
        best_idx = -1
        best_score = 0.0
        for idx, f_norm in enumerate(file_norms):
            if idx in used_files:
                continue
            sc = _match_score(track, f_norm)
            if sc > best_score:
                best_score = sc
                best_idx = idx
        if best_idx >= 0 and best_score >= 0.5:
            used_files.add(best_idx)
        else:
            missing.append(track)

    return missing


def _rescue_missing_tracks(
    missing_tracks: list[Track],
    target_dir: Path,
    cfg: PipelineConfig,
    convert_format: str,
) -> int:
    """Run a relaxed, desperate rescue pass for ONLY the missing tracks directly into target_dir."""
    if not missing_tracks:
        return 0
    names = ", ".join(f"{tr.artist} - {tr.title}" if tr.artist else tr.title for tr in missing_tracks[:5])
    suffix = t("dl_rescue_more", count=len(missing_tracks) - 5) if len(missing_tracks) > 5 else ""
    print(t("dl_rescue_start", count=len(missing_tracks), names=names, suffix=suffix))

    target_dir.mkdir(parents=True, exist_ok=True)
    rescue_export = CollectionExport(
        kind="playlist",
        name=target_dir.name,
        tracks=missing_tracks,
        total_tracks=len(missing_tracks),
    )
    with tempfile.TemporaryDirectory(prefix="slsk_rescue_") as tmp:
        rescue_csv = Path(tmp) / f"{target_dir.name}.csv"
        write_tracks_csv(rescue_export, rescue_csv, include_length=False)
        cmd = [
            str(cfg.sockseek_bin),
            str(rescue_csv),
            "-c",
            str(cfg.sockseek_conf),
            "-o",
            str(target_dir.parent),
            "--no-write-index",
            *_format_search_args(convert_format),
            "--artist-maybe-wrong",
            "--desperate",
            "--remove-ft",
            "--remove-brackets",
            "--length-tol=-1",
            "--no-skip-existing",
        ]
        return _run_sockseek(cmd)


def _write_missing_tracks_report(
    target_dir: Path,
    export: CollectionExport,
    missing_tracks: list[Track],
    downloaded_count: int,
    expected_count: int,
) -> Path:
    """Write a readable missing-tracks report inside target_dir (intentional exception to audio-only cleanup)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    report_path = target_dir / t("dl_report_filename")
    lines = [
        t("dl_report_header"),
        t("dl_report_collection", name=export.name),
        t("dl_report_counts", got=downloaded_count, expected=expected_count, missing=len(missing_tracks)),
        "",
    ]
    for idx, tr in enumerate(missing_tracks, start=1):
        base = f"{tr.artist} - {tr.title}" if tr.artist else tr.title
        if tr.album and tr.album.lower() not in base.lower():
            base = f"{base} [{tr.album}]"
        lines.append(f"{idx:02d}. {base}")
    lines.append("")
    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(t("dl_report_saved", path=report_path))
    return report_path


def _verify_and_rescue_tracks(
    export: CollectionExport,
    target_dir: Path,
    cfg: PipelineConfig,
    session_before_files: dict[Path, float],
    convert_format: str,
) -> None:
    """Verify downloaded track count against expected tracks and automatically rescue any missing tracks."""
    expected_tracks = export.tracks
    expected_count = max(export.total_tracks or 0, len(expected_tracks))
    if expected_count <= 0:
        return

    report_candidates = [target_dir / "BRANI_MANCANTI.txt", target_dir / "MISSING_TRACKS.txt"]
    current_audio = _new_audio_files(session_before_files, cfg.output_dir)
    if len(current_audio) >= expected_count:
        print(t("dl_check_complete", got=len(current_audio), expected=expected_count))
        for rp in report_candidates:
            if rp.is_file():
                try:
                    rp.unlink()
                except OSError:
                    pass
        return

    if not expected_tracks:
        print(t("dl_check_warn", got=len(current_audio), expected=expected_count))
        return

    missing = find_missing_tracks(expected_tracks, current_audio)
    if not missing:
        print(t("dl_check_partial", got=len(current_audio), expected=expected_count))
        return

    print(t("dl_check_missing", got=len(current_audio), expected=expected_count, missing=len(missing)))
    _rescue_missing_tracks(missing, target_dir, cfg, convert_format)

    after_audio = _new_audio_files(session_before_files, cfg.output_dir)
    still_missing = find_missing_tracks(expected_tracks, after_audio)
    if not still_missing or len(after_audio) >= expected_count:
        print(t("dl_check_rescued_all", got=len(after_audio), expected=expected_count))
        for rp in report_candidates:
            if rp.is_file():
                try:
                    rp.unlink()
                except OSError:
                    pass
    else:
        missed_list = "; ".join(f"{tr.artist} - {tr.title}" if tr.artist else tr.title for tr in still_missing)
        print(
            t(
                "dl_check_still_missing",
                got=len(after_audio),
                expected=expected_count,
                missing=len(still_missing),
                names=missed_list,
            )
        )
        _write_missing_tracks_report(
            target_dir=target_dir,
            export=export,
            missing_tracks=still_missing,
            downloaded_count=len(after_audio),
            expected_count=expected_count,
        )


def _snapshot_files(root: Path) -> dict[Path, float]:
    """Return a map of existing file paths to mtimes under output_dir."""
    if not root.is_dir():
        return {}
    snap: dict[Path, float] = {}
    for p in root.rglob("*"):
        if p.is_file():
            try:
                snap[p] = p.stat().st_mtime
            except OSError:
                pass
    return snap


def _new_audio_files(before: dict[Path, float], root: Path) -> list[Path]:
    after = _snapshot_files(root)
    result: list[Path] = []
    for path, mtime in after.items():
        if path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        if path not in before or mtime > before[path] + 0.001:
            result.append(path)
    return sorted(result)


def _cleanup_non_audio_files(before_files: dict[Path, float], before_dirs: set[Path], root: Path) -> int:
    """Immediately delete any non-audio files (covers, nfo, txt, cue, log, csv, etc.) downloaded in this session."""
    if not root.is_dir():
        return 0
    removed = 0
    for path in list(root.rglob("*")):
        if not path.is_file():
            continue
        if path in before_files:
            continue
        if path.name.lower() in PROTECTED_REPORT_NAMES:
            continue
        if path.suffix.lower() not in AUDIO_EXTENSIONS:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass

    # Remove any newly created subdirectories that are now empty (e.g. Artwork/, Scans/).
    dirs = sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
    for d in dirs:
        if d in before_dirs:
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    if removed:
        print(t("dl_cleanup_removed", count=removed))
    return removed


def _prune_empty_new_dirs(before_dirs: set[Path], root: Path) -> None:
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.is_dir() and entry not in before_dirs:
            try:
                if not any(entry.rglob("*")):
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass


def _run_sockseek(args: list[str]) -> int:
    proc = subprocess.run(args, check=False)
    return proc.returncode


def _run_sockseek_capture(args: list[str], timeout: float = 25.0) -> str:
    """Run a read-only sockseek query (e.g. --print json-all) and capture stdout safely."""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


_NON_STUDIO_FOLDER_RE = re.compile(
    r"\b(?:live(?:\s+at|\s+in|\s+from)?|concert|opera\s+house|bootleg|karaoke|"
    r"instrumental|8-?bit|tribute|cover(?:s)?|demos?|rehearsal|remixes)\b",
    re.IGNORECASE,
)
_GENERIC_TRACK_TITLES = {"intro", "outro", "interlude", "skit", "untitled", "prologue", "epilogue"}


def _pick_distinctive_track_title(tracks: list[Track]) -> str:
    """Pick the most distinctive track title (for self-titled albums by Soulseek-filtered artists)."""
    best = ""
    for tr in tracks:
        cleaned = re.sub(r"\s*[\(\[].*?[\)\]]", "", tr.title or "").strip()
        cleaned = re.sub(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", "", cleaned, flags=re.IGNORECASE).strip()
        norm = _norm_text(cleaned)
        if not norm or norm in _GENERIC_TRACK_TITLES or len(norm) < 4:
            continue
        if len(cleaned) > len(best):
            best = cleaned
    return best


def _extract_candidate_folder(audio_files: list[dict]) -> str:
    parents: list[str] = []
    for f in audio_files:
        raw = str(f.get("Filename") or "").replace("\\", "/").strip("/")
        parent = posixpath.dirname(raw)
        if parent:
            parents.append(parent)
    if not parents:
        return ""
    try:
        common = posixpath.commonpath(parents)
    except ValueError:
        common = parents[0]
    return common.strip("/")


def _select_verified_album_links(
    raw_json_output: str,
    export: CollectionExport,
    convert_format: str,
    max_links: int = 3,
) -> list[tuple[str, str, int]]:
    """Score `--print json-all` album candidates and return up to max_links verified (slsk_url, username, track_count).

    Protects against wrong-artist collisions and live/karaoke/bootleg folders when searching without
    a Soulseek DMCA-filtered artist name.
    """
    start = raw_json_output.find("[")
    end = raw_json_output.rfind("]")
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(raw_json_output[start : end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []

    artist_norm = _norm_text(export.artist)
    artist_tokens = [tok for tok in artist_norm.split() if len(tok) >= 2]
    album_norm = _norm_text(export.album or export.name)
    album_wants_non_studio = bool(_NON_STUDIO_FOLDER_RE.search(export.album or ""))
    expected_count = max(export.total_tracks or 0, len(export.tracks))
    pref_fmt = normalize_convert_format(convert_format)
    pref_exts = {"mp3": {".mp3"}, "aiff": {".aiff", ".aif", ".flac"}, "flac": {".flac"}}.get(pref_fmt, {".flac"})

    scored: list[tuple[float, str, str, int]] = []
    seen_folders: set[tuple[str, str]] = set()

    for item in data:
        if not isinstance(item, dict):
            continue
        user_obj = item.get("User") or {}
        username = str(user_obj.get("Username") or "").strip()
        files = item.get("Files") or []
        if not username or not isinstance(files, list):
            continue

        audio_files = [
            f for f in files
            if isinstance(f, dict) and Path(str(f.get("Filename") or "")).suffix.lower() in AUDIO_EXTENSIONS
        ]
        if not audio_files:
            continue
        folder = _extract_candidate_folder(audio_files)
        if not folder:
            continue
        dedup_key = (username.lower(), folder.lower())
        if dedup_key in seen_folders:
            continue
        seen_folders.add(dedup_key)

        combined_paths_norm = _norm_text(folder + " " + " ".join(str(f.get("Filename") or "") for f in audio_files[:5]))
        artist_hit = False
        if not artist_norm:
            artist_hit = True
        elif artist_norm in combined_paths_norm:
            artist_hit = True
        elif artist_tokens:
            hits = sum(1 for tok in artist_tokens if tok in combined_paths_norm)
            artist_hit = (hits / len(artist_tokens)) >= 0.7

        # Tracklist & duration match against expected tracks
        track_ratio = 0.0
        dur_diffs: list[int] = []
        if export.tracks:
            stems = [_norm_text(Path(str(f.get("Filename") or "").replace("\\", "/")).stem) for f in audio_files]
            lengths = [int(f.get("Length") or 0) for f in audio_files]
            used: set[int] = set()
            matched = 0
            for tr in export.tracks:
                best_i = -1
                best_s = 0.0
                for idx, st in enumerate(stems):
                    if idx in used:
                        continue
                    sc = _match_score(tr, st)
                    if sc > best_s:
                        best_s = sc
                        best_i = idx
                if best_i >= 0 and best_s >= 0.5:
                    used.add(best_i)
                    matched += 1
                    if tr.duration_sec and tr.duration_sec > 0 and lengths[best_i] > 0:
                        dur_diffs.append(abs(tr.duration_sec - lengths[best_i]))
            track_ratio = matched / len(export.tracks)

        # Hard safety guard: never download an unrelated artist's album!
        if artist_norm and not artist_hit and track_ratio < 0.6:
            continue

        score = 0.0
        if artist_hit:
            score += 50.0
        if album_norm and album_norm in _norm_text(folder):
            score += 18.0
        score += track_ratio * 40.0

        if dur_diffs:
            dur_diffs.sort()
            med_diff = dur_diffs[len(dur_diffs) // 2]
            if med_diff <= 8:
                score += 18.0
            elif med_diff <= 20:
                score += 6.0
            else:
                score -= 12.0

        if expected_count >= 2:
            if len(audio_files) == expected_count:
                score += 15.0
            elif len(audio_files) < expected_count:
                score -= 20.0
            elif len(audio_files) > expected_count + 5:
                score -= 10.0

        if not album_wants_non_studio and _NON_STUDIO_FOLDER_RE.search(folder):
            score -= 35.0

        if user_obj.get("HasFreeUploadSlot"):
            score += 10.0
        try:
            spd = float(user_obj.get("UploadSpeed") or 0.0)
            score += min(10.0, max(0.0, spd))
        except (TypeError, ValueError):
            pass

        exts = {Path(str(f.get("Filename") or "")).suffix.lower() for f in audio_files}
        if exts & pref_exts:
            score += 8.0

        slsk_url = f"slsk://{username}/{folder}/"
        scored.append((score, slsk_url, username, len(audio_files)))

    scored.sort(key=lambda row: row[0], reverse=True)
    return [(url, user, cnt) for _sc, url, user, cnt in scored[:max_links]]


def _try_album_without_artist(
    export: CollectionExport,
    base_cmd: list[str],
    cfg: PipelineConfig,
    session_before_files: dict[Path, float],
    convert_format: str,
    expected_count: int,
) -> tuple[int, list[Path]]:
    """Bypass Soulseek central-server artist DMCA filters by searching album/track title and verifying artist locally."""
    query = ""
    if export.album and _norm_text(export.album) != _norm_text(export.artist):
        safe_album = re.sub(r"\s+", " ", export.album.replace(",", " ")).strip()
        if safe_album:
            query = f"album={safe_album}"
    elif export.tracks:
        hint = _pick_distinctive_track_title(export.tracks)
        safe_hint = re.sub(r"\s+", " ", hint.replace(",", " ")).strip()
        if safe_hint:
            query = f"title={safe_hint}"
    if not query:
        return (1, [])

    print(t("dl_album_retry_no_artist"))
    probe_cmd = [
        base_cmd[0],
        query,
        "-a",
        *base_cmd[1:],
        "--print",
        "json-all",
    ]
    if expected_count >= 2:
        probe_cmd.extend(["--album-track-count", f"{expected_count}+"])

    raw_json = _run_sockseek_capture(probe_cmd, timeout=25.0)
    picks = _select_verified_album_links(raw_json, export, convert_format, max_links=3)
    if not picks:
        return (1, [])

    for slsk_url, username, track_cnt in picks:
        print(t("dl_album_verified_pick", user=username, count=track_cnt))
        before_dirs = {p for p in cfg.output_dir.iterdir() if p.is_dir()} if cfg.output_dir.is_dir() else set()
        dl_cmd = [
            base_cmd[0],
            slsk_url,
            "-a",
            "--incomplete-album-action",
            "keep",
            *base_cmd[1:],
        ]
        rc = _run_sockseek(dl_cmd)
        new_audio = _new_audio_files(session_before_files, cfg.output_dir)
        _prune_empty_new_dirs(before_dirs, cfg.output_dir)
        if new_audio:
            return (rc, new_audio)
    return (1, [])


def _build_album_query(export: CollectionExport) -> str:
    if export.artist and export.album:
        if " - " in export.artist and "," not in export.artist and "," not in export.album:
            return f"artist={export.artist}, album={export.album}"
        return f"{export.artist} - {export.album}"
    return export.album or export.name


def _platform_extra_args(export: CollectionExport) -> list[str]:
    if export.source_platform == "youtube":
        # YouTube uploads/vinyl rips frequently differ by >5s from Soulseek lossless releases.
        return ["--length-tol", "15", "--pref-length-tol", "8"]
    return []


def _format_search_args(convert_format: str) -> list[str]:
    """Tell Sockseek to prefer lightweight MP3 320 kbps when the user chose .mp3, or lossless otherwise."""
    fmt = normalize_convert_format(convert_format)
    if fmt == "mp3":
        return [
            "--pref-format",
            "mp3",
            "--pref-min-bitrate",
            "320",
            "--pref-max-bitrate",
            "320",
            "--format",
            "mp3,flac,aiff,wav",
        ]
    if fmt == "aiff":
        return [
            "--pref-format",
            "aiff,flac,wav",
            "--pref-min-bitrate",
            "320",
            "--format",
            "flac,aiff,wav,mp3",
        ]
    return [
        "--pref-format",
        "flac,aiff,wav",
        "--pref-min-bitrate",
        "320",
        "--format",
        "flac,aiff,wav,mp3",
    ]


def _maybe_convert(
    cfg: PipelineConfig,
    convert_format: str,
    before_files: dict[Path, float],
) -> None:
    fmt = normalize_convert_format(convert_format)
    new_audio = _new_audio_files(before_files, cfg.output_dir)
    if not new_audio:
        return
    convert_downloaded_flacs(
        downloaded_audio=new_audio,
        target_format=fmt,
        ffmpeg_bin=cfg.ffmpeg_bin,
        ffprobe_bin=cfg.ffprobe_bin,
        delete_original=True,
    )


def _open_in_finder(target: Path, reveal: bool = False) -> None:
    """Open a downloaded folder (or reveal a single file) in macOS Finder, Windows Explorer, or Linux File Manager."""
    if not target.exists():
        return
    if sys.platform == "darwin":
        cmd = ["/usr/bin/open", "-R", str(target)] if reveal else ["/usr/bin/open", str(target)]
        subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif os.name == "nt":
        if reveal:
            subprocess.run(
                ["explorer.exe", f"/select,{target}"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform.startswith("linux") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        if reveal and target.is_file():
            for fm, flag in (("nautilus", "--select"), ("dolphin", "--select")):
                fm_bin = shutil.which(fm)
                if fm_bin:
                    subprocess.Popen(
                        [fm_bin, flag, str(target)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return
            open_target = target.parent
        else:
            open_target = target
        xdg = shutil.which("xdg-open")
        if xdg:
            subprocess.Popen(
                [xdg, str(open_target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )


def _reveal_after_download(
    cfg: PipelineConfig,
    before_files: dict[Path, float],
    preferred_dir: Path | None,
) -> None:
    fm_label = (
        t("dl_fm_win")
        if os.name == "nt"
        else (t("dl_fm_linux") if sys.platform.startswith("linux") else t("dl_fm_mac"))
    )
    post_audio = _new_audio_files(before_files, cfg.output_dir)
    if len(post_audio) == 1 and post_audio[0].parent == cfg.output_dir:
        print(t("dl_open_item", fm=fm_label, path=post_audio[0]))
        _open_in_finder(post_audio[0], reveal=True)
        return

    target_dir: Path | None = None
    if post_audio:
        common = Path(os.path.commonpath([str(p.parent) for p in post_audio]))
        if common != cfg.output_dir and common.is_dir():
            target_dir = common
        elif preferred_dir and preferred_dir.is_dir():
            target_dir = preferred_dir
        elif common.is_dir():
            target_dir = common
    elif preferred_dir and preferred_dir.is_dir():
        target_dir = preferred_dir

    if target_dir is not None:
        print(t("dl_open_folder", fm=fm_label, path=target_dir))
        _open_in_finder(target_dir, reveal=False)


def _execute_download(
    export: CollectionExport,
    effective_kind: str,
    csv_path: Path,
    cfg: PipelineConfig,
    session_before_files: dict[Path, float],
    convert_format: str = "flac",
) -> tuple[int, Path | None]:
    extra_args = [
        "--no-write-index",
        *_format_search_args(convert_format),
        *_platform_extra_args(export),
    ]
    base_cmd = [
        str(cfg.sockseek_bin),
        "-c",
        str(cfg.sockseek_conf),
        "-o",
        str(cfg.output_dir),
        *extra_args,
    ]

    if effective_kind == "single_track" and export.tracks:
        tr = export.tracks[0]
        if not tr.artist:
            query = tr.title if "," in tr.title else f"title={tr.title}"
            if tr.duration_sec and tr.duration_sec > 0 and query.startswith("title="):
                query += f", length={tr.duration_sec}"
        elif "," not in tr.artist and "," not in tr.title:
            query = f"artist={tr.artist}, title={tr.title}"
            if tr.duration_sec and tr.duration_sec > 0:
                query += f", length={tr.duration_sec}"
        else:
            query = f"{tr.artist} - {tr.title}"
        print(t("dl_single_search", query=query))
        rc = _run_sockseek([base_cmd[0], query, "-s", *base_cmd[1:]])
        if not _new_audio_files(session_before_files, cfg.output_dir):
            print(t("dl_single_retry"))
            rc = _run_sockseek(
                [
                    base_cmd[0],
                    query,
                    "-s",
                    *base_cmd[1:],
                    "--artist-maybe-wrong",
                    "--desperate",
                    "--remove-ft",
                    "--remove-brackets",
                    "--length-tol=-1",
                ]
            )
        return rc, cfg.output_dir

    if effective_kind == "playlist":
        target_dir = cfg.output_dir / csv_path.stem
        print(t("dl_playlist_start", count=len(export.tracks), target=target_dir))
        rc = _run_sockseek([base_cmd[0], str(csv_path), *base_cmd[1:]])
        _verify_and_rescue_tracks(export, target_dir, cfg, session_before_files, convert_format)
        return rc, target_dir

    # Full Album mode: try complete album folder first, bypass artist server filters if 0 results,
    # verify track count, and rescue any missing tracks.
    expected_count = max(export.total_tracks or 0, len(export.tracks))
    album_query = _build_album_query(export)
    album_cmd = [
        base_cmd[0],
        album_query,
        "-a",
        "--incomplete-album-action",
        "keep",
        *base_cmd[1:],
    ]
    if expected_count >= 2:
        album_cmd.extend(["--album-track-count", f"{expected_count}+"])

    count_label = t("dl_album_expected", count=expected_count) if expected_count else ""
    print(t("dl_album_start", query=album_query, count_label=count_label))
    before_dirs = {p for p in cfg.output_dir.iterdir() if p.is_dir()}

    rc = _run_sockseek(album_cmd)
    new_audio = _new_audio_files(session_before_files, cfg.output_dir)
    _prune_empty_new_dirs(before_dirs, cfg.output_dir)

    # Pass 2: If artist+album yielded 0 files, the artist name may be filtered by the Soulseek server
    # (common for major-label artists like Gorillaz, Pink Floyd, Beatles, etc.). Search by album title
    # only and strictly verify artist + tracklist locally before downloading the exact slsk:// folder.
    if not new_audio and export.artist:
        rc2, new_audio2 = _try_album_without_artist(
            export=export,
            base_cmd=base_cmd,
            cfg=cfg,
            session_before_files=session_before_files,
            convert_format=convert_format,
            expected_count=expected_count,
        )
        if new_audio2:
            rc = rc2
            new_audio = new_audio2

    if rc == 0 and new_audio and (expected_count == 0 or len(new_audio) >= expected_count):
        print(t("dl_album_complete", got=len(new_audio), expected=expected_count or len(new_audio), dir=new_audio[0].parent))
        return 0, new_audio[0].parent

    if not export.tracks:
        if new_audio:
            print(t("dl_album_partial_no_list", count=len(new_audio), dir=new_audio[0].parent))
            return rc, new_audio[0].parent
        print(t("dl_album_not_found"))
        return rc or 1, None

    if not new_audio:
        print(t("dl_album_fallback"))
        target_dir = cfg.output_dir / csv_path.stem
        fallback_rc = _run_sockseek(
            [
                base_cmd[0],
                str(csv_path),
                *base_cmd[1:],
                "--artist-maybe-wrong",
                "--remove-ft",
                "--remove-brackets",
            ]
        )
        _verify_and_rescue_tracks(export, target_dir, cfg, session_before_files, convert_format)
        return fallback_rc, target_dir

    # Partial album folder downloaded (including rc == 0 with fewer tracks than expected):
    # keep fetched files and rescue ONLY the missing tracks directly into the same folder.
    partial_dir = new_audio[0].parent
    if partial_dir != cfg.output_dir:
        _verify_and_rescue_tracks(export, partial_dir, cfg, session_before_files, convert_format)
        return 0, partial_dir

    return rc, None


def download_collection(
    export: CollectionExport,
    cfg: PipelineConfig,
    export_only: bool = False,
    force_mode: str = "auto",
    convert_format: str | None = None,
    convert_aiff: bool | None = None,
    delete_original: bool = True,
    open_finder: bool = True,
    auto_tag: bool = True,
) -> int:
    """Export tracklist CSV, run Sockseek natively without Docker, convert FLAC if requested, tag audio, and open Finder."""
    if not cfg.sockseek_bin.is_file() and not export_only:
        raise FileNotFoundError(t("dl_bin_missing", path=cfg.sockseek_bin))
    if not cfg.sockseek_conf.is_file() and not export_only:
        raise FileNotFoundError(t("dl_conf_missing", path=cfg.sockseek_conf))

    csv_path = cfg.lists_dir / f"{export.name}.csv"
    if export.tracks:
        write_tracks_csv(export, csv_path)
        print(t("dl_export_csv", count=len(export.tracks), path=csv_path))
    else:
        print(t("dl_export_no_list", name=export.name))

    if export_only:
        return 0

    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    effective_kind = export.kind
    if force_mode == "tracks" and export.tracks:
        effective_kind = "playlist"
    elif force_mode == "album" and export.kind == "playlist":
        effective_kind = "album"

    effective_convert = (
        normalize_convert_format(convert_format)
        if convert_format is not None
        else (normalize_convert_format(convert_aiff) if convert_aiff is not None else "flac")
    )

    session_before_files = _snapshot_files(cfg.output_dir)
    session_before_dirs = {p for p in cfg.output_dir.rglob("*") if p.is_dir()} if cfg.output_dir.is_dir() else set()
    rc, preferred_dir = _execute_download(
        export=export,
        effective_kind=effective_kind,
        csv_path=csv_path,
        cfg=cfg,
        session_before_files=session_before_files,
        convert_format=effective_convert,
    )
    _cleanup_non_audio_files(session_before_files, session_before_dirs, cfg.output_dir)
    _maybe_convert(cfg, effective_convert, session_before_files)
    if auto_tag:
        post_audio = _new_audio_files(session_before_files, cfg.output_dir)
        if post_audio:
            try:
                tag_downloaded_files(post_audio, export, cfg)
            except Exception as exc:
                print(t("dl_tagger_skipped", exc=exc))
    if open_finder:
        _reveal_after_download(cfg, session_before_files, preferred_dir)
    return rc
