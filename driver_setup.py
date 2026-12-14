from __future__ import annotations
# ============================================================
#  driver_setup.py
#  Fixed: winreg (Windows only) wrapped in platform check
#  Added: Xvfb virtual display for Linux VPS
#  Fixed: per-run chromedriver binary copy — parallel UC jobs
#         were unlinking the shared driver → segfault (deleted)
# ============================================================
import os
import sys
import platform
import random
import logging
import subprocess
import re
import shutil
import threading
from contextlib import contextmanager

import undetected_chromedriver as uc
from selenium_stealth import stealth

import config

logger = logging.getLogger("AgentScraper")

# Serialize Chrome/driver startup — UC download/patch must be exclusive
_DRIVER_BUILD_LOCK = threading.Lock()

# ── Virtual Display (Linux/VPS only) ─────────────────────────
# One Xvfb per scrape run so parallel jobs do not share one screen/mouse.
_display = None  # legacy fallback (CLI / Realtor without run_id)
_displays_lock = threading.Lock()
_run_displays: dict[str, object] = {}


def _display_env_str(value) -> str | None:
    """os.environ values must be str; pyvirtualdisplay may return int display numbers."""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        return s if s.startswith(":") else f":{s}"
    if isinstance(value, int):
        return f":{value}"
    return str(value)


def _run_id_key() -> str | None:
    run_id = getattr(config, "RUN_ID", None)
    if not run_id:
        return None
    return str(run_id)


def start_virtual_display():
    """Legacy: single shared Xvfb (fallback only)."""
    global _display
    if platform.system() != "Linux":
        return
    if _display is not None:
        return
    try:
        from pyvirtualdisplay import Display
        _display = Display(visible=False, size=(1920, 1080))
        _display.start()
        disp_str = _display_env_str(_display.display)
        if disp_str:
            os.environ["DISPLAY"] = disp_str
        logger.info("✅  Virtual display started (shared Xvfb %s)", disp_str or _display.display)
    except Exception as e:
        logger.warning(f"⚠️  Could not start virtual display: {e}")


def stop_virtual_display():
    """Stop legacy shared Xvfb."""
    global _display
    if _display:
        try:
            _display.stop()
            logger.info("🛑  Virtual display stopped")
        except Exception:
            pass
        _display = None


def start_virtual_display_for_run(run_id: str | None = None) -> str | None:
    """
    Dedicated Xvfb for one scrape run (parallel-safe Chrome + captcha).
    Returns DISPLAY value e.g. ':99', or None on Windows / failure.
    """
    if platform.system() != "Linux":
        return os.environ.get("DISPLAY")

    rid = run_id or _run_id_key()
    if not rid:
        start_virtual_display()
        return os.environ.get("DISPLAY")

    with _displays_lock:
        existing = _run_displays.get(rid)
        if existing is not None:
            raw = getattr(existing, "display", None)
            return _display_env_str(raw) or os.environ.get("DISPLAY")

    try:
        from pyvirtualdisplay import Display
        disp = Display(visible=False, size=(1920, 1080))
        disp.start()
        display_var = _display_env_str(disp.display)
        with _displays_lock:
            _run_displays[rid] = disp
        logger.info("✅  Per-run Xvfb for %s → %s", rid, display_var)
        return display_var
    except Exception as e:
        logger.warning("⚠️  Per-run Xvfb failed for %s (%s) — shared fallback", rid, e)
        start_virtual_display()
        return os.environ.get("DISPLAY")


def stop_virtual_display_for_run(run_id: str | None = None) -> None:
    rid = run_id or _run_id_key()
    if not rid:
        return
    with _displays_lock:
        disp = _run_displays.pop(rid, None)
    if disp is not None:
        try:
            disp.stop()
            logger.info("🛑  Per-run Xvfb stopped for %s", rid)
        except Exception:
            pass


def push_run_display(run_id: str | None = None) -> str | None:
    """Point process DISPLAY at this run's Xvfb. Returns previous DISPLAY."""
    if platform.system() != "Linux":
        return None
    rid = run_id or _run_id_key()
    if not rid:
        return os.environ.get("DISPLAY")
    with _displays_lock:
        disp = _run_displays.get(rid)
    if disp is None:
        return os.environ.get("DISPLAY")
    display_var = _display_env_str(disp.display)
    if not display_var:
        return os.environ.get("DISPLAY")
    prev = os.environ.get("DISPLAY")
    os.environ["DISPLAY"] = display_var
    return prev


def pop_run_display(previous: str | None) -> None:
    if previous is None:
        os.environ.pop("DISPLAY", None)
    else:
        os.environ["DISPLAY"] = previous


@contextmanager
def run_display_context(run_id: str | None = None):
    """
    Temporarily set DISPLAY for pyautogui captcha on this run's Xvfb.
    os.environ is process-wide — use with _CAPTCHA_LOCK in captcha_handler.
    """
    prev = push_run_display(run_id)
    try:
        if platform.system() == "Linux":
            try:
                import pyautogui._pyautogui_x11 as x11
                from Xlib.display import Display
                try:
                    x11._display.close()
                except Exception:
                    pass
                x11._display = Display(os.environ.get("DISPLAY"))
            except Exception:
                pass
        yield
    finally:
        pop_run_display(prev)


# ── Chrome Version Detection ──────────────────────────────────
def _get_chrome_version() -> int:
    # ── Windows only ─────────────────────────────────────────
    if platform.system() == "Windows":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Google\Chrome\BLBeacon"
            )
            v, _ = winreg.QueryValueEx(key, "version")
            major = int(v.split(".")[0])
            logger.info(f"🔍  Chrome {v} → major={major}")
            return major
        except Exception:
            pass

    # ── Linux / Mac ───────────────────────────────────────────
    for path in [
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium-browser",
        "/usr/bin/chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]:
        try:
            r = subprocess.run(
                [path, "--version"],
                capture_output=True, text=True, timeout=5
            )
            m = re.search(r"(\d+)\.", r.stdout)
            if m:
                major = int(m.group(1))
                logger.info(f"🔍  Chrome major={major}")
                return major
        except Exception:
            continue

    logger.warning("⚠️  Could not detect Chrome version — defaulting to 136")
    return 136


def build_driver() -> uc.Chrome:
    """Build and return an undetected Chrome driver (serialized for parallel runs)."""
    with _DRIVER_BUILD_LOCK:
        return _build_driver_unlocked()


# One permanent "warm" profile is reused by whichever scrape is running alone.
# Zillow remembers a browser that already solved a captcha, so later runs are not
# challenged again (a brand-new profile every run is challenged every time).
# A second scrape running at the same time can't share it (Chrome locks the
# profile), so it falls back to its own throw-away profile under runs/.
_WARM_PROFILE_NAME = "zillow_warm"
_PROXY_PROFILE_NAME = "zillow_warm_proxy"   # separate profile for runs through the proxy
_zillow_fwd: dict = {}                       # run key -> LocalAuthProxy
_warm_lock = threading.Lock()
_warm_owner: str | None = None


def _clear_stale_profile_locks(profile_dir: str) -> None:
    """Remove Chrome lock files and old per-run chromedrivers left by a killed run."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        path = os.path.join(profile_dir, name)
        try:
            if os.path.lexists(path):
                os.remove(path)
        except OSError:
            pass
    try:
        for name in os.listdir(profile_dir):
            if name.startswith("chromedriver_"):
                try:
                    os.remove(os.path.join(profile_dir, name))
                except OSError:
                    pass
    except OSError:
        pass


def release_profile_for_run(run_id: str | None) -> None:
    """Free the warm profile once this run's Chrome is closed."""
    global _warm_owner
    with _warm_lock:
        if run_id and _warm_owner == str(run_id):
            _warm_owner = None
    fwd = _zillow_fwd.pop(str(run_id or ""), None)
    if fwd:
        try:
            fwd.stop()
        except Exception:
            pass


def _profile_dir_for_run() -> str:
    """
    Pick the Chrome profile for this scrape.
    - First (or only) running scrape: the permanent warm profile.
    - A scrape running alongside it: chrome_profile/runs/<run_id>
      (sharing one profile across parallel jobs locks/crashes Chrome on Linux).
    """
    global _warm_owner
    base = os.path.join(os.path.dirname(__file__), "chrome_profile")
    run_id = getattr(config, "RUN_ID", None)
    if run_id:
        rid = str(run_id)
        with _warm_lock:
            if _warm_owner in (None, rid):
                first_claim = _warm_owner is None
                _warm_owner = rid
                warm = os.path.join(
                    base,
                    _PROXY_PROFILE_NAME if config.ZILLOW_PROXY_SERVER else _WARM_PROFILE_NAME,
                )
                os.makedirs(warm, exist_ok=True)
                if first_claim:
                    _clear_stale_profile_locks(warm)
                return warm
        return os.path.join(base, "runs", rid)
    return getattr(config, "CHROME_PROFILE_DIR", None) or base


def _chromedriver_basename() -> str:
    return "chromedriver.exe" if platform.system() == "Windows" else "chromedriver"


def _is_uc_patched(path: str) -> bool:
    """True if this binary was patched by undetected_chromedriver."""
    try:
        with open(path, "rb") as fh:
            return b"undetected chromedriver" in fh.read()
    except OSError:
        return False


def _ensure_driver_template(chrome_version: int) -> str:
    """
    One patched chromedriver template for this Chrome major version.
    Never used directly by a live scrape — only copied per run.

    Important (Linux): never run Patcher.auto() against the shared default
    path while another scrape is live — os.unlink() succeeds on a running
    binary and causes: segfault in undetected_chromedriver (deleted).

    Windows notes:
      - UC's unzip uses os.rename() which fails C:→D: (WinError 17)
      - and fails if the default AppData binary already exists (WinError 183)
      So we unzip ourselves into a temp folder, copy to D:, then patch.
    """
    import tempfile
    import zipfile

    base = os.path.join(os.path.dirname(__file__), "chrome_profile", "uc_driver_template")
    os.makedirs(base, exist_ok=True)
    template = os.path.join(base, _chromedriver_basename())
    marker = os.path.join(base, f".patched_v{chrome_version}")

    if (
        os.path.isfile(template)
        and os.path.isfile(marker)
        and _is_uc_patched(template)
        and os.path.getsize(template) > 500_000
    ):
        return template

    logger.info(
        "🔧  Building patched chromedriver template for Chrome %s …",
        chrome_version,
    )

    # Remove only files inside the template folder (never ~/.undetected_chromedriver)
    for name in os.listdir(base):
        path = os.path.join(base, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass

    from undetected_chromedriver.patcher import Patcher

    patcher = Patcher(
        force=False,
        version_main=chrome_version,
        user_multi_procs=False,
    )
    release = patcher.fetch_release_number()
    patcher.version_main = release.version[0]
    patcher.version_full = release

    # Clear stale UC default binary (WinError 183 if left behind)
    for stale in (getattr(patcher, "executable_path", None),):
        if not stale:
            continue
        try:
            if os.path.isfile(stale):
                os.remove(stale)
                logger.info("🧹  Removed stale chromedriver: %s", stale)
        except OSError as e:
            logger.warning("Could not remove stale chromedriver %s: %s", stale, e)

    # Download zip, extract in a temp dir on whatever drive, then COPY to D: template
    zip_fp = patcher.fetch_package()
    try:
        if not patcher.is_old_chromedriver:
            inner_rel = os.path.join(
                f"chromedriver-{patcher.platform_name}", patcher.exe_name
            )
        else:
            inner_rel = patcher.exe_name

        with tempfile.TemporaryDirectory(prefix="uc_drv_") as tmp:
            with zipfile.ZipFile(zip_fp, mode="r") as zf:
                zf.extractall(tmp)
            extracted = os.path.join(tmp, inner_rel)
            if not os.path.isfile(extracted):
                # Fallback: search for chromedriver binary in the zip tree
                found = None
                for root, _dirs, files in os.walk(tmp):
                    for name in files:
                        if name.lower() in {"chromedriver.exe", "chromedriver"}:
                            found = os.path.join(root, name)
                            break
                    if found:
                        break
                if not found:
                    raise RuntimeError(
                        f"chromedriver binary not found inside package (looked for {inner_rel})"
                    )
                extracted = found

            shutil.copy2(extracted, template)
    finally:
        try:
            if os.path.isfile(zip_fp):
                os.remove(zip_fp)
        except OSError:
            pass

    if not os.path.isfile(template):
        raise RuntimeError(f"Failed to create chromedriver template at {template}")

    try:
        os.chmod(template, 0o755)
    except OSError:
        pass

    # Patch the D: template in place (never touch UC AppData rename path)
    patcher.executable_path = template
    patcher._custom_exe_path = True
    if not _is_uc_patched(template):
        patcher.patch_exe()

    with open(marker, "w", encoding="utf-8") as fh:
        fh.write(str(chrome_version))

    logger.info("✅  Chromedriver template ready: %s", template)
    return template


def _per_run_driver_executable(profile_dir: str, chrome_version: int) -> str:
    """
    Copy the patched template into this run's folder.

    Critical: each live scrape must have its OWN chromedriver inode.
    Sharing UC's default binary causes:
      segfault in undetected_chromedriver (deleted)
    when a second job re-patches / unlinks the shared file.
    """
    template = _ensure_driver_template(chrome_version)
    run_id = getattr(config, "RUN_ID", None) or f"pid{os.getpid()}"
    # Sanitize for filesystem
    safe_id = re.sub(r"[^\w.\-]+", "_", str(run_id))[:80]
    dest_name = f"chromedriver_{safe_id}"
    if platform.system() == "Windows":
        dest_name += ".exe"
    dest = os.path.join(profile_dir, dest_name)

    os.makedirs(profile_dir, exist_ok=True)
    if os.path.isfile(dest):
        try:
            os.remove(dest)
        except OSError:
            dest = os.path.join(
                profile_dir,
                f"chromedriver_{safe_id}_{os.getpid()}"
                + (".exe" if platform.system() == "Windows" else ""),
            )

    shutil.copy2(template, dest)
    try:
        os.chmod(dest, 0o755)
    except OSError:
        pass

    logger.info("📁  Per-run chromedriver: %s", dest)
    return dest


def _apply_consistent_persona(driver) -> None:
    """
    The code already presents a Windows desktop (platform Win32, Intel WebGL) but
    Chrome on the VPS still sent a Linux User-Agent / client hints. Make the
    User-Agent, client hints and platform agree (and timezone, with a proxy).
    """
    try:
        ver = str(driver.capabilities.get("browserVersion") or "150.0.0.0")
        major = ver.split(".")[0]
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
        driver.execute_cdp_cmd("Network.setUserAgentOverride", {
            "userAgent": ua,
            "acceptLanguage": "en-US,en;q=0.9",
            "platform": "Win32",
            "userAgentMetadata": {
                "brands": [
                    {"brand": "Not.A/Brand", "version": "8"},
                    {"brand": "Chromium", "version": major},
                    {"brand": "Google Chrome", "version": major},
                ],
                "fullVersionList": [
                    {"brand": "Not.A/Brand", "version": "8.0.0.0"},
                    {"brand": "Chromium", "version": ver},
                    {"brand": "Google Chrome", "version": ver},
                ],
                "platform": "Windows",
                "platformVersion": "10.0.0",
                "architecture": "x86",
                "model": "",
                "mobile": False,
                "bitness": "64",
                "wow64": False,
            },
        })
    except Exception as e:
        logger.warning("⚠️  Could not set consistent user-agent: %s", e)
    # Xvfb has no window manager, so Chrome never gets window focus:
    # document.hasFocus() is false, which a real browser never reports.
    try:
        driver.execute_cdp_cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})
    except Exception as e:
        logger.warning("⚠️  Could not enable focus emulation: %s", e)
    if getattr(config, "ZILLOW_PROXY_SERVER", ""):
        try:
            driver.execute_cdp_cmd(
                "Emulation.setTimezoneOverride", {"timezoneId": "America/New_York"}
            )
        except Exception as e:
            logger.warning("⚠️  Could not set timezone: %s", e)


def _build_driver_unlocked() -> uc.Chrome:
    """Internal: create Chrome after the build lock is held."""

    run_id = _run_id_key()
    display_str = start_virtual_display_for_run(run_id)
    prev_display = os.environ.get("DISPLAY")
    if display_str:
        os.environ["DISPLAY"] = display_str

    try:
        chrome_version = _get_chrome_version()
        profile_dir = _profile_dir_for_run()
        os.makedirs(profile_dir, exist_ok=True)
        logger.info(
            "📁  Profile dir: %s  |  DISPLAY=%s",
            profile_dir,
            os.environ.get("DISPLAY", "(none)"),
        )

        driver_path = _per_run_driver_executable(profile_dir, chrome_version)

        opts = uc.ChromeOptions()

        opts.add_argument("--profile-directory=Default")

        if config.ZILLOW_PROXY_SERVER:
            from ip_settings import parse_proxy_parts
            from local_auth_proxy import (
                start_local_auth_proxy_from_parts, chrome_proxy_server_arg,
            )
            parts = parse_proxy_parts(config.ZILLOW_PROXY_SERVER)
            fwd = start_local_auth_proxy_from_parts(parts)
            if fwd:
                _zillow_fwd[str(run_id or "")] = fwd
            opts.add_argument(f"--proxy-server={chrome_proxy_server_arg(parts, fwd)}")
            logger.info("🌐  Zillow traffic via proxy %s:%s", parts.get("host"), parts.get("port"))
        opts.add_argument("--disable-blink-features=AutomationControlled")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-infobars")
        opts.add_argument("--disable-popup-blocking")
        opts.add_argument("--ignore-certificate-errors")
        opts.add_argument("--lang=en-US,en;q=0.9")
        if sys.platform.startswith("linux"):
            # No GPU on a VPS: use software WebGL so the browser still has WebGL
            opts.add_argument("--use-gl=angle")
            opts.add_argument("--use-angle=swiftshader")
            opts.add_argument("--enable-unsafe-swiftshader")
            opts.add_argument("--ignore-gpu-blocklist")
        else:
            opts.add_argument("--disable-gpu")
        # Lower RAM use on small VPS when several Chromes run together
        opts.add_argument("--disable-extensions")
        opts.add_argument("--disable-background-networking")
        opts.add_argument("--disable-sync")
        opts.add_argument("--metrics-recording-only")
        opts.add_argument("--mute-audio")
        opts.add_argument("--renderer-process-limit=3")

        w = config.WINDOW_WIDTH  + random.randint(-20, 20)
        h = config.WINDOW_HEIGHT + random.randint(-20, 20)
        opts.add_argument(f"--window-size={w},{h}")
        opts.add_argument("--start-maximized")

        if config.HEADLESS:
            opts.add_argument("--headless=new")

        logger.info(
            "🔧  Building driver  |  Chrome %s  |  Headless=%s  |  isolated driver",
            chrome_version,
            config.HEADLESS,
        )

        driver = uc.Chrome(
            options=opts,
            version_main=chrome_version,
            use_subprocess=True,
            user_data_dir=profile_dir,
            driver_executable_path=driver_path,
            patcher_force_close=False,
        )

        try:
            driver.set_window_position(0, 0)
            driver.set_window_size(config.WINDOW_WIDTH, config.WINDOW_HEIGHT)
        except Exception:
            pass

        stealth(driver,
                languages=["en-US", "en"],
                vendor="Google Inc.",
                platform="Win32",
                webgl_vendor="Intel Inc.",
                renderer="Intel Iris OpenGL Engine",
                fix_hairline=True)

        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": """
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
                Object.defineProperty(navigator, 'platform', {get: () => 'Win32'});
                window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){}, app: {} };
            """
        })

        if sys.platform.startswith("linux"):
            _apply_consistent_persona(driver)

        logger.info("✅  Driver ready (isolated chromedriver + display)")
        try:
            driver.set_page_load_timeout(50)
        except Exception:
            pass
        return driver
    finally:
        if prev_display is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = prev_display
