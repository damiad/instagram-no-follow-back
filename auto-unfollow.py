#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "playwright>=1.45.0",
# ]
# ///
import argparse
import glob
import importlib.util
import json
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_MIN_BATCH = 24
DEFAULT_MAX_BATCH = 51
DEFAULT_MIN_DELAY = 1.5
DEFAULT_MAX_DELAY = 3.5
SKIPPED_MIN_DELAY = 0.8
SKIPPED_MAX_DELAY = 1.5
DEFAULT_STATE_FILE = os.path.join(SCRIPT_DIR, "unfollow_state.json")
DEFAULT_PROFILE_DIR = os.path.join(SCRIPT_DIR, ".playwright-profile")
INSTAGRAM_URL = "https://www.instagram.com/"
LOGIN_TIMEOUT_SECONDS = 600

RATE_LIMIT_PHRASES = (
    "try again later",
    "action blocked",
    "we restrict certain activity",
    "please wait a few minutes",
    "suspicious login",
    "confirm it's you",
    "challenge_required",
)


class FatalStopError(Exception):
    """Raised on rate limits, action blocks, or logged-out/challenge states."""


def load_detector_module():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    detector_path = os.path.join(script_dir, "non-follow-back-detector.py")
    spec = importlib.util.spec_from_file_location("detector", detector_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_non_followers(detector, export_dir=None):
    path, following_data, followers = detector.load_export_data(export_dir)
    non_followers = [
        (username, following_data[username])
        for username in (following_data.keys() - followers)
    ]
    # Oldest first, deterministic tie-breaker by username
    non_followers.sort(key=lambda item: (item[1], item[0]))
    return path, non_followers


def load_state(state_file):
    if not os.path.exists(state_file):
        return {
            "cursor": 0,
            "unfollowed": [],
            "skipped": [],
            "failed": [],
            "last_run": None,
        }
    with open(state_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("cursor", 0)
    data.setdefault("unfollowed", [])
    data.setdefault("skipped", [])
    data.setdefault("failed", [])
    data.setdefault("last_run", None)
    return data


def save_state(state_file, state):
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    tmp_file = f"{state_file}.tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, state_file)


def check_for_fatal_state(page, response=None):
    if response is not None and response.status == 429:
        raise FatalStopError("HTTP 429 rate limit from Instagram.")

    url = (page.url or "").lower()
    if "/accounts/login" in url or "/challenge/" in url or "/accounts/suspended" in url:
        raise FatalStopError(f"Redirected to auth/challenge page: {page.url}")

    try:
        body_text = page.locator("body").inner_text(timeout=3000).lower()
    except Exception:
        return

    for phrase in RATE_LIMIT_PHRASES:
        if phrase in body_text:
            raise FatalStopError(f"Instagram block/rate-limit detected: '{phrase}'")


def is_connection_error(error):
    text = str(error)
    return "net::ERR_" in text or ("Page.goto" in text and "Timeout" in text)


def wait_until_visible(locator, timeout=10000):
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        locator.first.wait_for(state="visible", timeout=timeout)
    except PlaywrightTimeoutError:
        pass  # The caller checks what is on the page and reports the problem.


def unfollow_user(page, username, profile_url):
    from playwright.sync_api import Error as PlaywrightError

    try:
        response = page.goto(profile_url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightError as e:
        if is_connection_error(e):
            raise FatalStopError("Lost connection to Instagram. Check your internet and run again.") from e
        raise
    wait_until_visible(
        page.locator('header button:has-text("Follow"), main button:has-text("Follow"), '
                     'header button:has-text("Requested"), main button:has-text("Requested")')
        .or_(page.get_by_text("page isn't available"))
    )
    time.sleep(random.uniform(0.5, 1.0))
    check_for_fatal_state(page, response)

    body_text = page.locator("body").inner_text(timeout=5000).lower()
    if "sorry, this page isn't available" in body_text or "page isn't available" in body_text:
        return "skipped", "profile unavailable"

    # Find the Following / Requested button in the profile header
    following_btn = page.locator(
        'header button:has-text("Following"), '
        'header button:has-text("Requested"), '
        'main button:has-text("Following"), '
        'main button:has-text("Requested")'
    ).first

    if following_btn.count() == 0:
        follow_btn = page.locator('header button:has-text("Follow"), main button:has-text("Follow")').first
        if follow_btn.count() > 0:
            return "skipped", "already not following"
        raise RuntimeError("Could not find 'Following' button on profile.")

    following_btn.click(timeout=10000)
    time.sleep(random.uniform(0.3, 0.6))

    # Confirm in the modal dialog
    confirm_btn = page.locator(
        'div[role="dialog"] button:has-text("Unfollow"), '
        'div[role="dialog"] span:has-text("Unfollow"), '
        'button:has-text("Unfollow")'
    ).first

    wait_until_visible(confirm_btn, timeout=5000)
    if confirm_btn.count() == 0:
        raise RuntimeError("Could not find 'Unfollow' confirmation button.")

    confirm_btn.click(timeout=10000)
    time.sleep(random.uniform(0.4, 0.8))
    check_for_fatal_state(page)
    return "unfollowed", None


def open_instagram(page, attempts=3):
    from playwright.sync_api import Error as PlaywrightError

    for attempt in range(1, attempts + 1):
        try:
            page.goto(INSTAGRAM_URL, wait_until="domcontentloaded", timeout=30000)
            return
        except PlaywrightError as e:
            if not is_connection_error(e):
                raise
            print(f"Instagram did not load (try {attempt}/{attempts}).")
            if attempt < attempts:
                time.sleep(5)
    raise FatalStopError("Instagram did not load. Check your internet and run again.")


def is_logged_in(page):
    # Instagram sets this cookie only after a full login, whatever the login form looks like.
    return any(c["name"] == "sessionid" and c["value"] for c in page.context.cookies(INSTAGRAM_URL))


def ensure_logged_in(page):
    open_instagram(page)
    if not is_logged_in(page):
        print("\nNot logged in yet. Log into Instagram in the browser window.")
        print("The script continues by itself after you log in (waiting up to 10 minutes)...")
        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        while not is_logged_in(page):
            if time.monotonic() > deadline:
                raise FatalStopError("Still not logged in after 10 minutes.")
            page.wait_for_timeout(1000)
        print("Logged in.")
        page.wait_for_timeout(3000)
        open_instagram(page)
    page.wait_for_timeout(2000)
    check_for_fatal_state(page)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Gradually unfollow oldest Instagram non-followers with saved cursor state."
    )
    parser.add_argument("--export-dir", help="Path to followers_and_following directory.")
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Path to cursor state JSON.")
    parser.add_argument("--profile-dir", default=DEFAULT_PROFILE_DIR, help="Persistent browser profile dir.")
    parser.add_argument("--min-batch", type=int, default=DEFAULT_MIN_BATCH, help="Min accounts per run (default: 24).")
    parser.add_argument("--max-batch", type=int, default=DEFAULT_MAX_BATCH, help="Max accounts per run (default: 51).")
    parser.add_argument("--count", type=int, help="Exact number of accounts for this run (overrides random batch).")
    parser.add_argument("--min-delay", type=float, default=DEFAULT_MIN_DELAY, help="Min seconds between unfollows.")
    parser.add_argument("--max-delay", type=float, default=DEFAULT_MAX_DELAY, help="Max seconds between unfollows.")
    parser.add_argument(
        "--continue-on-error",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Continue on per-profile errors (default: true). Rate limits always stop.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview the next batch without opening a browser.")
    parser.add_argument("--show-browser", action="store_true", help="Show the Chrome window while running (hidden by default).")
    parser.add_argument("--reset", action="store_true", help="Reset saved cursor state before running.")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    if args.min_batch < 1 or args.max_batch < args.min_batch:
        print("Error: --min-batch must be >= 1 and <= --max-batch.")
        return 1

    if args.reset and os.path.exists(args.state_file):
        os.remove(args.state_file)
        print(f"Reset state file: {args.state_file}")

    detector = load_detector_module()
    try:
        export_path, non_followers = load_non_followers(detector, args.export_dir)
    except FileNotFoundError as e:
        print(f"Error: {e}")
        return 1

    state = load_state(args.state_file)
    total = len(non_followers)
    start_cursor = state["cursor"]

    if start_cursor >= total:
        print(f"All done! Cursor ({start_cursor}) has reached the end of {total} non-followers.")
        return 0

    batch_size = args.count if args.count is not None else random.randint(args.min_batch, args.max_batch)
    end_cursor = min(start_cursor + batch_size, total)
    batch = non_followers[start_cursor:end_cursor]

    print(f"Export: {export_path}")
    print(f"Total non-followers (oldest -> newest): {total}")
    print(f"Cursor: #{start_cursor + 1} to #{end_cursor} (batch size: {len(batch)})")

    if args.dry_run:
        print("\n[DRY RUN] Would process:")
        for offset, (username, ts) in enumerate(batch, start=start_cursor + 1):
            date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d") if ts else "unknown"
            print(f"  {offset}. {username} (followed {date_str}) -> {detector.profile_url(username)}")
        print(f"\nNext run would resume at cursor #{end_cursor + 1}.")
        return 0

    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        print("Error: Playwright is not installed.")
        print("Run with uv: uv run auto-unfollow.py")
        return 1

    run_unfollowed = 0
    run_skipped = 0
    run_failed = 0

    def launch_browser(p, headless=True):
        kwargs = {
            "user_data_dir": os.path.abspath(args.profile_dir),
            "headless": headless,
            "viewport": {"width": 1280, "height": 900},
            "args": ["--hide-crash-restore-bubble"],
        }
        if headless:
            # Use full Chromium: the default headless shell wipes cookies saved by the visible browser.
            kwargs["channel"] = "chromium"
        try:
            return p.chromium.launch_persistent_context(**kwargs)
        except PlaywrightError as e:
            if "Executable doesn't exist" not in str(e):
                raise
            print("Chromium not found. Installing it now...")
            subprocess.run(
                [sys.executable, "-m", "playwright", "install", "chromium"],
                check=True,
            )
            return p.chromium.launch_persistent_context(**kwargs)

    headless = not args.show_browser
    with sync_playwright() as p:
        context = launch_browser(p, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            try:
                open_instagram(page)
                if not is_logged_in(page):
                    if headless:
                        context.close()
                        context = launch_browser(p, headless=False)
                        page = context.pages[0] if context.pages else context.new_page()
                    ensure_logged_in(page)
                    if headless:
                        context.close()
                        context = launch_browser(p, headless=True)
                        page = context.pages[0] if context.pages else context.new_page()
                        open_instagram(page)
                page.wait_for_timeout(2000)
                check_for_fatal_state(page)
            except FatalStopError as e:
                print(f"\nSTOPPING SAFELY: {e}")
                return 2

            for idx, (username, _ts) in enumerate(batch, start=start_cursor):
                url = detector.profile_url(username)
                print(f"[{idx + 1}/{total}] {username} ({url}) ... ", end="", flush=True)

                did_unfollow = False
                try:
                    status, reason = unfollow_user(page, username, url)
                    if status == "unfollowed":
                        did_unfollow = True
                        state["unfollowed"].append(username)
                        run_unfollowed += 1
                        print("unfollowed")
                    else:
                        state["skipped"].append({"username": username, "reason": reason})
                        run_skipped += 1
                        print(f"skipped ({reason})")
                except FatalStopError as e:
                    print(f"\nSTOPPING SAFELY: {e}")
                    print(f"Cursor saved at #{idx + 1} (will retry {username} next run).")
                    save_state(args.state_file, state)
                    return 2
                except Exception as e:
                    state["failed"].append({"username": username, "error": str(e)})
                    run_failed += 1
                    print(f"error ({e})")
                    if not args.continue_on_error:
                        state["cursor"] = idx + 1
                        save_state(args.state_file, state)
                        print(f"Stopping due to --no-continue-on-error. Cursor saved at #{idx + 2}.")
                        return 1

                # Advance and persist cursor after every single account
                state["cursor"] = idx + 1
                save_state(args.state_file, state)

                if idx + 1 < end_cursor:
                    if did_unfollow:
                        delay = random.uniform(args.min_delay, args.max_delay)
                    else:
                        delay = random.uniform(SKIPPED_MIN_DELAY, SKIPPED_MAX_DELAY)
                    print(f"  waiting {delay:.1f}s...")
                    time.sleep(delay)
        except KeyboardInterrupt:
            print(f"\nInterrupted. Cursor saved at #{state['cursor'] + 1}.")
            save_state(args.state_file, state)
        finally:
            context.close()

    print(
        f"\nDone! Unfollowed: {run_unfollowed}, Skipped: {run_skipped}, Failed: {run_failed}. "
        f"Next run resumes at #{state['cursor'] + 1}/{total}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
