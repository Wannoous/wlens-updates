#!/usr/bin/env python3
"""Black-box CI test for the W Lens APK already present in this repository.

The script deliberately records inconclusive UI automation as inconclusive.
It only claims indexing/OCR/search success when the UI hierarchy provides
evidence beyond the typed query itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path.cwd()
APK = ROOT / "wlens" / "W-Lens.apk"
EVIDENCE = ROOT / "ci-evidence"
IMAGES = EVIDENCE / "generated-images"
PACKAGE = "com.Wannoous.wlens"
ACTIVITY = "com.wannoous.wlens.MainActivity"
EXPECTED_SIZE = 52_851_167
EXPECTED_SHA256 = "b0eb096d0596de2890847f0e58fc850b02c1d81a6c7a31f74982ec149f462271"

summary: dict[str, object] = {
    "apk_identity": "not_checked",
    "emulator": "unknown",
    "install": "not_attempted",
    "ui_shown": "unknown",
    "indexing": "unknown",
    "english_search": "not_attempted",
    "arabic_search": "not_attempted",
    "settings_update_backup": "not_attempted",
    "fatal_errors": "unknown",
    "notes": [],
}
command_log: list[str] = []


def note(message: str) -> None:
    print(message, flush=True)
    summary["notes"].append(message)  # type: ignore[union-attr]


def run(args: list[str], *, timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess[str]:
    rendered = " ".join(args)
    print(f"$ {rendered}", flush=True)
    try:
        result = subprocess.run(
            args,
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        output = result.stdout or ""
        returncode = result.returncode
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        output += f"\nTIMEOUT after {timeout}s\n"
        returncode = 124
        result = subprocess.CompletedProcess(args, returncode, output, None)
    command_log.append(f"$ {rendered}\n[exit {returncode}]\n{output.rstrip()}\n")
    if output:
        print(output.rstrip(), flush=True)
    if check and returncode != 0:
        raise RuntimeError(f"Command failed ({returncode}): {rendered}")
    return result


def adb(*args: str, timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess[str]:
    return run(["adb", *args], timeout=timeout, check=check)


def adb_shell(*args: str, timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess[str]:
    return adb("shell", *args, timeout=timeout, check=check)


def save_text(name: str, text: str) -> None:
    (EVIDENCE / name).write_text(text, encoding="utf-8", errors="replace")


def capture(label: str) -> tuple[Path | None, list[dict[str, str]]]:
    """Capture screenshot + UI hierarchy. Returns screenshot path and nodes."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-") or "capture"
    shot = EVIDENCE / f"{safe}.png"
    try:
        with shot.open("wb") as handle:
            result = subprocess.run(
                ["adb", "exec-out", "screencap", "-p"],
                cwd=ROOT,
                stdout=handle,
                stderr=subprocess.PIPE,
                timeout=60,
                check=False,
            )
        command_log.append(
            f"$ adb exec-out screencap -p > {shot.name}\n[exit {result.returncode}]\n"
            f"{result.stderr.decode('utf-8', 'replace').rstrip()}\n"
        )
        if result.returncode != 0 or shot.stat().st_size == 0:
            shot = None  # type: ignore[assignment]
    except Exception as exc:  # evidence collection must not hide the test result
        note(f"Screenshot {label} failed: {exc}")
        shot = None  # type: ignore[assignment]

    nodes: list[dict[str, str]] = []
    dump_remote = "/sdcard/wlens-window-dump.xml"
    dump_local = EVIDENCE / f"{safe}.xml"
    adb_shell("uiautomator", "dump", dump_remote, timeout=60)
    pulled = adb("pull", dump_remote, str(dump_local), timeout=60)
    if pulled.returncode == 0 and dump_local.exists():
        try:
            root = ET.parse(dump_local).getroot()
            for element in root.iter("node"):
                nodes.append(dict(element.attrib))
        except Exception as exc:
            note(f"UI dump {label} could not be parsed: {exc}")
    texts = []
    for node in nodes:
        for key in ("text", "content-desc", "resource-id"):
            value = (node.get(key) or "").strip()
            if value:
                texts.append(value)
    save_text(f"{safe}-ui-text.txt", "\n".join(dict.fromkeys(texts)) + "\n")
    return shot, nodes


def node_label(node: dict[str, str]) -> str:
    return " ".join(
        part.strip()
        for part in (node.get("text", ""), node.get("content-desc", ""), node.get("resource-id", ""))
        if part and part.strip()
    )


def bounds_center(node: dict[str, str]) -> tuple[int, int] | None:
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if not match:
        return None
    x1, y1, x2, y2 = map(int, match.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def tap_node(node: dict[str, str], why: str) -> bool:
    center = bounds_center(node)
    if not center:
        return False
    note(f"Tapping {why}: {node_label(node)!r} at {center}")
    result = adb_shell("input", "tap", str(center[0]), str(center[1]), timeout=30)
    time.sleep(2)
    return result.returncode == 0


def find_nodes(nodes: list[dict[str, str]], patterns: list[str]) -> list[dict[str, str]]:
    compiled = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
    return [node for node in nodes if any(pattern.search(node_label(node)) for pattern in compiled)]


def tap_first(nodes: list[dict[str, str]], patterns: list[str], why: str) -> bool:
    candidates = find_nodes(nodes, patterns)
    # Prefer explicitly clickable nodes, then smaller controls over containers.
    candidates.sort(
        key=lambda n: (
            n.get("clickable") != "true",
            (bounds_center(n) is None),
        )
    )
    for candidate in candidates:
        if tap_node(candidate, why):
            return True
    return False


def foreground_text() -> str:
    parts = []
    for args in (
        ("dumpsys", "window", "windows"),
        ("dumpsys", "activity", "activities"),
    ):
        result = adb_shell(*args, timeout=60)
        parts.append(result.stdout or "")
    text = "\n".join(parts)
    save_text("foreground-dumpsys.txt", text)
    return text


def app_is_foreground() -> bool:
    text = foreground_text()
    return PACKAGE in text and (
        "mCurrentFocus" in text or "mFocusedApp" in text or "topResumedActivity" in text
    ) and bool(re.search(rf"(mCurrentFocus|mFocusedApp|topResumedActivity)[^\n]*{re.escape(PACKAGE)}", text))


def generate_images() -> list[Path]:
    from PIL import Image, ImageDraw, ImageFont, features

    IMAGES.mkdir(parents=True, exist_ok=True)
    font_candidates = [
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    arabic_candidates = [
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    latin_path = next((p for p in font_candidates if Path(p).exists()), None)
    arabic_path = next((p for p in arabic_candidates if Path(p).exists()), latin_path)
    if not latin_path:
        raise RuntimeError("No usable font found for generated test images")
    latin = ImageFont.truetype(latin_path, 92)
    latin_small = ImageFont.truetype(latin_path, 64)
    arabic = ImageFont.truetype(arabic_path, 96)
    has_raqm = bool(features.check("raqm"))
    note(f"Generated-image fonts: latin={latin_path}, arabic={arabic_path}, raqm={has_raqm}")

    specs = [
        (
            "wlens-test-english.png",
            [(latin, "W LENS OCR TEST", {}), (latin, "BLUEORANGE42", {}), (latin_small, "GREENAPPLE7", {})],
        ),
        (
            "wlens-test-arabic.png",
            [
                (arabic, "تفاحة حمراء", {"direction": "rtl", "language": "ar"} if has_raqm else {}),
                (arabic, "مكتبة الصور", {"direction": "rtl", "language": "ar"} if has_raqm else {}),
                (arabic, "بحث عربي", {"direction": "rtl", "language": "ar"} if has_raqm else {}),
            ],
        ),
        (
            "wlens-test-mixed.png",
            [
                (latin, "BLUEORANGE42", {}),
                (arabic, "تفاحة حمراء", {"direction": "rtl", "language": "ar"} if has_raqm else {}),
                (latin_small, "W LENS MIXED IMAGE", {}),
            ],
        ),
    ]
    paths: list[Path] = []
    for filename, lines in specs:
        image = Image.new("RGB", (1400, 900), "white")
        draw = ImageDraw.Draw(image)
        y = 120
        for font, text, kwargs in lines:
            # Anchor at the right for Arabic so RTL text remains inside the image.
            x = 1320 if kwargs.get("direction") == "rtl" else 80
            anchor = "ra" if kwargs.get("direction") == "rtl" else "la"
            draw.text((x, y), text, font=font, fill="black", anchor=anchor, **kwargs)
            y += 190
        path = IMAGES / filename
        image.save(path, format="PNG")
        paths.append(path)
    return paths


def handle_permission_or_onboarding(nodes: list[dict[str, str]]) -> bool:
    """Tap one obvious allow/continue control. Returns True if it tapped."""
    # Android permission controller / all-files settings can appear despite
    # pre-granting. A switch on that screen is safe to enable in the emulator.
    labels = " | ".join(node_label(node) for node in nodes)
    if re.search(r"All files access|الوصول إلى جميع الملفات|إدارة جميع الملفات", labels, re.IGNORECASE):
        switches = [
            node
            for node in nodes
            if "Switch" in node.get("class", "") and node.get("checked") != "true"
        ]
        if switches and tap_node(switches[0], "all-files-access switch"):
            adb_shell("input", "keyevent", "4", timeout=30)
            time.sleep(2)
            return True

    patterns = [
        r"^Allow$",
        r"While using the app",
        r"Only this time",
        r"^سماح$",
        r"أثناء استخدام التطبيق",
        r"^Grant$",
        r"منح الإذن",
        r"تفعيل الإذن",
        r"^Continue$",
        r"^Get started$",
        r"^Start$",
        r"^ابدأ$",
        r"^متابعة$",
        r"^التالي$",
        r"^موافق$",
        r"^OK$",
    ]
    return tap_first(nodes, patterns, "permission/onboarding control")


def wait_for_ui_and_indexing() -> list[dict[str, str]]:
    deadline = time.time() + 240
    tapped_index_labels: set[str] = set()
    last_nodes: list[dict[str, str]] = []
    saw_progress = False
    stable_rounds = 0

    while time.time() < deadline:
        _, nodes = capture("04-indexing-poll")
        last_nodes = nodes
        labels = [node_label(node) for node in nodes]
        joined = "\n".join(labels)
        if handle_permission_or_onboarding(nodes):
            stable_rounds = 0
            continue

        progress = bool(
            re.search(
                r"ProgressBar|indexing|scanning|processing|جارٍ|جاري|يتم الآن|قيد الفهرسة|٪|%",
                joined,
                re.IGNORECASE,
            )
        )
        saw_progress = saw_progress or progress

        index_candidates = find_nodes(
            nodes,
            [
                r"start indexing",
                r"index (now|photos|images)",
                r"scan (now|photos|images)",
                r"بدء الفهرسة",
                r"ابدأ الفهرسة",
                r"فهرسة الصور",
                r"مسح الصور",
                r"إعادة الفهرسة",
                r"^فهرسة$",
            ],
        )
        tapped = False
        for candidate in index_candidates:
            label = node_label(candidate)
            if label not in tapped_index_labels and tap_node(candidate, "indexing control"):
                tapped_index_labels.add(label)
                tapped = True
                break
        if tapped:
            summary["indexing"] = "started_by_ui_automation"
            stable_rounds = 0
            continue

        has_search = bool(
            find_nodes(nodes, [r"search", r"بحث", r"ابحث"])
            or any("EditText" in node.get("class", "") for node in nodes)
        )
        completed_text = bool(
            re.search(
                r"indexing complete|scan complete|completed|ready|اكتملت الفهرسة|انتهت الفهرسة|جاهز",
                joined,
                re.IGNORECASE,
            )
        )
        if completed_text:
            summary["indexing"] = "completed_text_visible"
            break
        if has_search and not progress:
            stable_rounds += 1
            # Give automatic indexing a chance even if no progress widget is
            # exposed through accessibility.
            if stable_rounds >= 4:
                summary["indexing"] = (
                    "progress_seen_then_search_ui_stable"
                    if saw_progress
                    else "search_ui_stable_no_progress_evidence"
                )
                break
        else:
            stable_rounds = 0
        time.sleep(10)

    if summary["indexing"] == "unknown":
        summary["indexing"] = "inconclusive_timeout_or_unexpected_ui"
    capture("05-after-indexing-wait")
    return last_nodes


def perform_search(query: str, label: str) -> str:
    _, nodes = capture(f"06-before-{label}-search")
    edit_nodes = [node for node in nodes if "EditText" in node.get("class", "")]
    if not edit_nodes:
        # Some Compose search bars expose a clickable placeholder instead.
        if tap_first(nodes, [r"^search", r"search photos", r"^بحث", r"ابحث في"], "search entry"):
            _, nodes = capture(f"06-{label}-search-entry-open")
            edit_nodes = [node for node in nodes if "EditText" in node.get("class", "")]
    if not edit_nodes:
        return "inconclusive_no_edit_field_found"

    if not tap_node(edit_nodes[0], f"{label} search field"):
        return "inconclusive_could_not_focus_search_field"

    # Clear any previous query. KEYCODE_MOVE_END=123, KEYCODE_DEL=67.
    adb_shell("input", "keyevent", "123", timeout=30)
    for _ in range(40):
        adb_shell("input", "keyevent", "67", timeout=30)
    # adb input text cannot contain literal spaces; our queries have none.
    result = adb_shell("input", "text", query, timeout=30)
    time.sleep(1)
    _, typed_nodes = capture(f"07-{label}-query-typed")
    typed_values = [(node.get("text") or "") for node in typed_nodes]
    if not any(query in value for value in typed_values):
        note(f"{label} query was not visible in UI after adb input; returncode={result.returncode}")
        return "inconclusive_query_not_entered"

    adb_shell("input", "keyevent", "66", timeout=30)  # Enter/search
    time.sleep(8)
    _, result_nodes = capture(f"08-{label}-search-results")
    labels = [node_label(node) for node in result_nodes]
    joined = "\n".join(labels)
    query_occurrences = joined.count(query)
    filename_visible = bool(re.search(r"wlens-test-(english|arabic|mixed)\.png", joined, re.IGNORECASE))
    no_results = bool(
        re.search(r"no results|not found|لا توجد نتائج|لم يتم العثور|لا نتائج", joined, re.IGNORECASE)
    )
    if filename_visible or query_occurrences >= 2:
        return "result_evidence_in_ui"
    if no_results:
        return "no_results_shown"
    return "inconclusive_results_not_identifiable_from_ui_hierarchy"


def inspect_settings_update_backup() -> None:
    _, nodes = capture("09-before-settings")
    opened = tap_first(
        nodes,
        [r"^settings$", r"الإعدادات", r"more options", r"خيارات إضافية"],
        "settings/overflow control",
    )
    if not opened:
        summary["settings_update_backup"] = "inconclusive_settings_entry_not_found"
        return
    _, nodes = capture("10-settings-or-menu")
    findings: list[str] = []

    if tap_first(nodes, [r"check for updates", r"فحص التحديث", r"التحقق من التحديث", r"^update", r"^تحديث"], "update check"):
        time.sleep(8)
        capture("11-update-check")
        findings.append("update_screen_or_action_opened_no_install_attempted")
        adb_shell("input", "keyevent", "4", timeout=30)
        time.sleep(2)
        _, nodes = capture("12-after-update-check")

    if tap_first(nodes, [r"backup", r"النسخ الاحتياطي", r"نسخة احتياطية"], "backup entry"):
        time.sleep(3)
        capture("13-backup-screen")
        findings.append("backup_screen_opened_no_destructive_action_attempted")
        adb_shell("input", "keyevent", "4", timeout=30)
        time.sleep(2)

    summary["settings_update_backup"] = ";".join(findings) if findings else "settings_opened_update_backup_entries_not_identified"


def write_summary() -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    save_text("commands.log", "\n".join(command_log))
    save_text("summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    lines = ["# W Lens CI emulator test summary", ""]
    for key, value in summary.items():
        if key == "notes":
            continue
        lines.append(f"- {key}: {value}")
    lines.extend(["", "## Notes", ""])
    lines.extend(f"- {item}" for item in summary["notes"])  # type: ignore[union-attr]
    save_text("summary.txt", "\n".join(lines) + "\n")
    print("\n".join(lines), flush=True)


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    core_failure = False
    try:
        if not APK.exists():
            raise RuntimeError(f"APK missing: {APK}")
        digest = hashlib.sha256(APK.read_bytes()).hexdigest()
        size = APK.stat().st_size
        save_text("apk-identity.txt", f"path={APK}\nsize={size}\nsha256={digest}\n")
        if size != EXPECTED_SIZE or digest != EXPECTED_SHA256:
            summary["apk_identity"] = f"mismatch size={size} sha256={digest}"
            raise RuntimeError("APK identity mismatch; refusing to test a different file")
        summary["apk_identity"] = "matched_expected_size_and_sha256"

        adb("wait-for-device", timeout=180, check=True)
        props = adb_shell("getprop", timeout=60).stdout or ""
        save_text("device-properties.txt", props)
        interesting = {}
        for key in (
            "ro.build.version.sdk",
            "ro.build.version.release",
            "ro.product.cpu.abilist",
            "ro.product.model",
            "sys.boot_completed",
        ):
            match = re.search(rf"\[{re.escape(key)}\]: \[([^\]]*)\]", props)
            interesting[key] = match.group(1) if match else "unknown"
        summary["emulator"] = json.dumps(interesting, ensure_ascii=False)
        save_text("emulator-summary.json", json.dumps(interesting, ensure_ascii=False, indent=2) + "\n")

        image_paths = generate_images()
        adb_shell("mkdir", "-p", "/sdcard/Pictures/WLensCI", timeout=60)
        for path in image_paths:
            adb("push", str(path), f"/sdcard/Pictures/WLensCI/{path.name}", timeout=120, check=True)
            adb_shell(
                "am",
                "broadcast",
                "-a",
                "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                "-d",
                f"file:///sdcard/Pictures/WLensCI/{path.name}",
                timeout=60,
            )
        time.sleep(5)
        media_query = adb_shell(
            "content",
            "query",
            "--uri",
            "content://media/external/images/media",
            "--projection",
            "_id:_display_name:relative_path",
            timeout=60,
        )
        save_text("mediastore-images.txt", media_query.stdout or "")

        install = adb("install", "-r", "-g", str(APK), timeout=300)
        save_text("install.txt", install.stdout or "")
        if install.returncode != 0 or "Success" not in (install.stdout or ""):
            summary["install"] = f"failed_exit_{install.returncode}"
            raise RuntimeError("APK installation failed")
        summary["install"] = "success"

        # API 30 permissions. READ_MEDIA_IMAGES is API 33+, so grant attempts
        # are recorded but not treated as failures on API 30.
        for permission in (
            "android.permission.READ_EXTERNAL_STORAGE",
            "android.permission.WRITE_EXTERNAL_STORAGE",
            "android.permission.READ_MEDIA_IMAGES",
            "android.permission.POST_NOTIFICATIONS",
        ):
            adb_shell("pm", "grant", PACKAGE, permission, timeout=60)
        for op in ("MANAGE_EXTERNAL_STORAGE", "LEGACY_STORAGE", "READ_EXTERNAL_STORAGE"):
            adb_shell("appops", "set", "--uid", PACKAGE, op, "allow", timeout=60)
        package_dump = adb_shell("dumpsys", "package", PACKAGE, timeout=60)
        save_text("package-dumpsys.txt", package_dump.stdout or "")
        appops = adb_shell("appops", "get", PACKAGE, timeout=60)
        save_text("appops.txt", appops.stdout or "")

        adb_shell("logcat", "-c", timeout=60)
        launch = adb_shell(
            "am",
            "start",
            "-W",
            "-n",
            f"{PACKAGE}/{ACTIVITY}",
            timeout=120,
        )
        save_text("launch.txt", launch.stdout or "")
        time.sleep(10)
        capture("01-after-launch")
        pid = adb_shell("pidof", PACKAGE, timeout=60)
        save_text("pid.txt", pid.stdout or "")
        foreground = app_is_foreground()
        summary["ui_shown"] = "yes_foreground_activity_detected" if foreground else "not_confirmed"
        if not foreground:
            # A permission/onboarding activity can precede MainActivity.
            _, nodes = capture("02-launch-permission-check")
            if handle_permission_or_onboarding(nodes):
                time.sleep(5)
                capture("03-after-permission-or-onboarding")
                foreground = app_is_foreground()
                summary["ui_shown"] = (
                    "yes_after_permission_or_onboarding" if foreground else "not_confirmed_after_permission_step"
                )
        if not foreground:
            core_failure = True
            note("W Lens UI/foreground activity was not confirmed after launch.")
        else:
            wait_for_ui_and_indexing()
            summary["english_search"] = perform_search("BLUEORANGE42", "english")
            summary["arabic_search"] = perform_search("تفاحة", "arabic")
            inspect_settings_update_backup()
            capture("14-final-ui")

        meminfo = adb_shell("dumpsys", "meminfo", PACKAGE, timeout=60)
        save_text("meminfo.txt", meminfo.stdout or "")
    except Exception as exc:
        core_failure = True
        note(f"Core test failure: {exc}")
        try:
            capture("99-failure-ui")
        except Exception as capture_exc:
            note(f"Failure evidence capture also failed: {capture_exc}")
    finally:
        try:
            logcat = adb_shell("logcat", "-d", "-v", "threadtime", timeout=120)
            log_text = logcat.stdout or ""
            save_text("logcat.txt", log_text)
            fatal_patterns = [
                r"FATAL EXCEPTION",
                r"UnsatisfiedLinkError",
                r"ANR in com\.Wannoous\.wlens",
                r"Process com\.Wannoous\.wlens.*has died",
            ]
            hits = []
            for line in log_text.splitlines():
                if PACKAGE in line and any(re.search(pattern, line) for pattern in fatal_patterns):
                    hits.append(line)
                elif re.search(r"FATAL EXCEPTION|UnsatisfiedLinkError", line):
                    hits.append(line)
            save_text("fatal-error-lines.txt", "\n".join(dict.fromkeys(hits)) + ("\n" if hits else ""))
            summary["fatal_errors"] = f"{len(set(hits))} matching lines" if hits else "none_found_in_logcat"
            if hits:
                core_failure = True
        except Exception as exc:
            summary["fatal_errors"] = f"logcat_collection_failed: {exc}"
            core_failure = True
        write_summary()

    return 1 if core_failure else 0


if __name__ == "__main__":
    sys.exit(main())
