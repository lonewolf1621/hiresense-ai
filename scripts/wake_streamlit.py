"""Open the Streamlit Community Cloud app in a real browser and wake it if asleep.

Streamlit Cloud apps sleep after about 12 hours without visitors, and a plain
HTTP GET does not wake them (the page is a static shell until JavaScript and
the WebSocket connect). This uses headless Chromium via Playwright, clicks the
"wake up" button when it is shown, and checks that the app itself rendered.

    python scripts/wake_streamlit.py https://hiresense-ai-vishal.streamlit.app "HireSense"
"""
import sys
import time

from playwright.sync_api import sync_playwright

WAKE_TEXT = "get this app back up"
# Text the app always shows on its first screen, accepted as well as the expected
# word, so a wording change to the landing tab can't raise a false "down" alarm.
APP_MARKERS = ("CV ↔ Job Matcher",)


def app_text_frame(f):
    try:
        return f.locator("body").inner_text(timeout=2000)
    except Exception:
        return ""


def app_text(page):
    texts = []
    for frame in page.frames:
        try:
            texts.append(frame.locator("body").inner_text(timeout=2000))
        except Exception:
            pass
    return "\n".join(texts)


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else "https://hiresense-ai-vishal.streamlit.app"
    expect = sys.argv[2] if len(sys.argv) > 2 else "HireSense"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        page.wait_for_timeout(8000)

        woke = False
        button = page.locator(f"button:has-text('{WAKE_TEXT}')")
        if button.count():
            print("App was asleep, clicking the wake-up button")
            button.first.click()
            woke = True

        start = time.time()
        while time.time() - start < 300:
            text = app_text(page)
            seen = expect.lower() in text.lower() or any(m.lower() in text.lower() for m in APP_MARKERS)
            if seen and WAKE_TEXT not in text.lower():
                print(f"OK   app rendered after {time.time() - start:.0f}s (woken={woke})")
                # TEMPORARY live check (diag branch only): run the sample match.
                import re as _re
                fr = next(f for f in page.frames if "Try sample CV" in app_text_frame(f))
                fr.get_by_role("button", name="Try sample CV + job").click()
                page.wait_for_timeout(4000)
                fr.locator("button", has_text=_re.compile(r"^\W*Match$")).first.click()
                page.wait_for_timeout(15000)
                txt = " ".join(app_text(page).split())
                for probe in ("Why this score?", "Strengthen these first", "Was this score about right?",
                              "Overall match"):
                    print(f"PROBE {probe!r}: {probe in txt}")
                api = page.request.get("https://hiresense-ai-3k4d.onrender.com/openapi.json").json()
                print("PROBE api /api/feedback:", "/api/feedback" in api.get("paths", {}))
                browser.close()
                return
            page.wait_for_timeout(10_000)
        page.screenshot(path="streamlit_failure.png", full_page=True)
        # Print what the page did show, so the cause is readable in the job log
        # (an error page, the sleep screen, a half-loaded app...).
        seen = " ".join(app_text(page).split())[:1500]
        print(f"Visible text at failure ({len(page.frames)} frames): {seen or '(none)'}")
        browser.close()
        raise SystemExit(f"FAIL app did not show '{expect}' within 5 minutes")


if __name__ == "__main__":
    main()
