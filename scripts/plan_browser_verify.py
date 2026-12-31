# Browser-level verification for /plan/ (Playwright + vendored MapLibre, WebGL via swiftshader).
# Plans a route, then replans twice with different budgets, probing map state (layers,
# source features, canvas) and capturing page/console errors after each step.
# Usage: /tmp/pw-venv/bin/python scripts/plan_browser_verify.py [BASE_URL]
# (one-time setup: python3 -m venv /tmp/pw-venv && /tmp/pw-venv/bin/pip install playwright
#  && /tmp/pw-venv/bin/playwright install chromium)
# Regression this guards: MapLibre 3.6.2 setStyle() applies object styles synchronously
# WITHOUT firing style.load — gating replan rendering on that event silently dropped all
# plan layers (fixed in c2a7691: skip setStyle unless theme changed; await isStyleLoaded()).
import json, sys, time
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8010"
SHOT = "/home/agent/.hermes/profiles/unlazy-portfolio-manager/cache/scratch"

STATE_JS = """
() => {
  const m = (typeof map !== 'undefined' && map) ? map : null;
  const c = document.querySelector('#map canvas');
  let srcFeatures = null;
  try { if (m && m.getSource && m.getSource('plan')) srcFeatures = m.querySourceFeatures('plan').length; } catch (e) { srcFeatures = 'ERR:' + e.message; }
  return {
    resultShown: document.getElementById('result').style.display,
    metaText: (document.getElementById('meta') || {textContent:''}).textContent.slice(0, 130),
    statusText: (document.getElementById('status') || {textContent:''}).textContent.slice(0, 110),
    hasMap: !!m,
    mapLoaded: m && m.loaded ? m.loaded() : null,
    layerIds: m && m.getStyle ? m.getStyle().layers.map(l => l.id) : null,
    srcFeatures: srcFeatures,
    canvas: c ? { w: c.width, h: c.height } : null,
  };
}
"""

SUBMIT_JS = """
(budget) => {
  const b = document.getElementById('budget');
  b.value = budget;
  b.dispatchEvent(new Event('input', { bubbles: true }));
  b.dispatchEvent(new Event('change', { bubbles: true }));
  document.getElementById('plan-form').requestSubmit();
  return 'submitted';
}
"""

errors = []
with sync_playwright() as pw:
    browser = pw.chromium.launch(
        headless=True,
        args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
              "--disable-dev-shm-usage", "--no-proxy-server"],
    )
    page = browser.new_page(viewport={"width": 1280, "height": 950})
    page.on("pageerror", lambda e: errors.append(f"PAGEERROR: {str(e)[:220]}"))
    page.on("console", lambda m: errors.append(f"CONSOLE-{m.type}: {m.text[:220]}") if m.type == "error" else None)

    page.goto(BASE + "/plan/", wait_until="load", timeout=30000)
    print("loaded:", page.title())
    page.fill("#origin", "65 Pearl St, Buffalo, NY")
    page.fill("#destination", "1020 Humboldt Pkwy, Buffalo, NY")

    print("=== PLAN #1 (budget 10) ===")
    page.evaluate(SUBMIT_JS, "10")
    page.wait_for_function(
        """() => { try { const m = (typeof map !== 'undefined' && map) ? map : null;
             return document.getElementById('result').style.display === 'block' && m && m.loaded()
               && m.getSource && m.getSource('plan') && m.querySourceFeatures('plan').length > 0; } catch(e) { return false; } }""",
        timeout=90000)
    s1 = page.evaluate(STATE_JS)
    print("state1:", json.dumps(s1))
    page.screenshot(path=SHOT + "/pw-before.png")

    for budget, tag in [("30", "REPLAN 10->30"), ("45", "REPLAN 30->45")]:
        print(f"=== {tag} ===")
        meta_before = s1["metaText"] if tag.startswith("REPLAN 10") else page.evaluate(STATE_JS)["metaText"]
        page.evaluate(SUBMIT_JS, budget)
        # wait for a FRESH render (meta changes) — then let the map settle
        try:
            page.wait_for_function(
                """(prev) => { const el = document.getElementById('meta');
                     return el && el.textContent.slice(0,130) !== prev && el.textContent.length > 10; }""",
                arg=meta_before, timeout=90000)
        except Exception as e:
            print("  (fresh-render wait failed:", str(e)[:100], ")")
        time.sleep(8)  # style.load -> applyPlanData -> tiles
        s = page.evaluate(STATE_JS)
        print(f"state after {tag}:", json.dumps(s))
        page.screenshot(path=SHOT + f"/pw-after-{budget}.png")
        s1 = s

    print("=== ERRORS (%d) ===" % len(errors))
    for e in errors[-12:]:
        print(" ", e)
    browser.close()
print("DONE")
