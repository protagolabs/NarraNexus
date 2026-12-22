"""Run with Playwright after building frontend/dist. No live API or SDK calls."""
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
APP = "http://localhost:5173"
HOST = "https://agent.narra.nexus"
GRID = "https://grid.example.test"


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page()
        page.set_default_timeout(5000)
        posts = []

        def serve(route):
            url = route.request.url
            if route.request.method == "POST":
                posts.append(url)
                return route.abort()
            if url == APP + "/config.js":
                return route.fulfill(content_type="text/javascript", body="""
                    window.__NARRANEXUS_CONFIG__={mode:"cloud",apiUrl:"",
                        netmindAuthApi:"https://auth.example.test"}
                """)
            if url == APP + "/login":
                return route.fulfill(path=DIST / "index.html")
            if url.startswith(APP + "/assets/"):
                asset = (DIST / "assets" / url.split("/")[-1]).resolve()
                if asset.is_relative_to(DIST) and asset.is_file():
                    return route.fulfill(path=asset)
            if url == HOST + "/power-captcha.html":
                return route.fulfill(path=DIST / "power-captcha.html")
            if url.startswith("https://www.recaptcha.net/recaptcha/enterprise.js?"):
                return route.fulfill(content_type="text/javascript", body="""
                    const trigger = document.querySelector('.g-recaptcha');
                    trigger.onclick = () => {
                        const nested = document.createElement('iframe');
                        nested.src = 'https://grid.example.test/';
                        document.body.appendChild(nested);
                    };
                    trigger.disabled = false;
                """)
            if url == GRID + "/":
                return route.fulfill(content_type="text/html", body="<button>Grid</button>")
            return route.abort()

        page.route("**/*", serve)
        page.goto(APP + "/login")
        password = page.locator("input[type=password]").first
        page.locator("input[type=email]").first.fill("local@example.test")
        password.fill("example-only")
        bridge = """() => {
            HTMLDialogElement.prototype.showModal = undefined;
            Object.defineProperty(navigator, 'platform', {value: 'MacIntel'});
            window.handlers = {};
            window.menus = new Set();
            window.latest = Number(sessionStorage.latest || 0);
            window.__TAURI__ = {
                core: {invoke: async (cmd, args) => {
                    if (cmd === 'reserve_power_challenge') {
                        sessionStorage.allocated = Number(sessionStorage.allocated || 0) + 1;
                        return Number(sessionStorage.allocated);
                    }
                    if (cmd !== 'power_challenge_menu') return;
                    if (window.rejectInstall && args.enabled) return false;
                    if (window.delay === (args.enabled ? 'install' : 'remove')) {
                        window.delay = null;
                        await new Promise(resolve => window.resume = resolve);
                    }
                    if (args.generation < latest) return false;
                    if (args.enabled && args.generation !== Number(sessionStorage.allocated)) return false;
                    sessionStorage.latest = args.generation;
                    window.latest = args.generation;
                    if (args.enabled) {
                        menus.add('power-verification');
                        window.menu = args.attempt;
                        return true;
                    } else if (window.menu === args.attempt) {
                        menus.delete('power-verification');
                        window.menu = null;
                    }
                }},
                event: {listen: async (key, fn) => {
                    handlers[key] = fn;
                    return () => delete handlers[key];
                }}
            };
        }"""
        page.evaluate(bridge)
        for command in ("focus", "cancel"):
            password.press("Enter")
            grid = page.frame_locator("dialog iframe").frame_locator("iframe").locator("button")
            grid.focus()
            assert grid.evaluate("el => document.activeElement === el")
            page.wait_for_function("!!window.menu")
            page.evaluate("cmd => handlers['power-' + cmd + '-' + menu]()", command)
            if command == "focus":
                assert page.evaluate("document.activeElement === document.querySelector('dialog button')")
                page.keyboard.press("Enter")
            page.wait_for_function("!document.querySelector('dialog') && !window.menu")
            assert page.evaluate("Object.keys(handlers).length === 0")
            assert password.input_value() == "example-only"
        for delayed in ("install", "remove"):
            page.evaluate("delay => window.delay = delay", delayed)
            password.press("Enter")
            if delayed == "install":
                page.wait_for_function("!!window.resume")
            else:
                page.wait_for_function("!!window.menu")
            page.locator("dialog button").click()
            page.wait_for_function("!!window.resume")
            old = page.evaluate("window.menu")
            password.press("Enter")
            grid.focus()
            page.wait_for_function("old => !!window.menu && window.menu !== old", arg=old)
            current = page.evaluate("window.menu")
            page.evaluate("() => { window.resume(); window.resume = null; }")
            page.wait_for_function("Object.keys(handlers).length === 2")
            assert page.evaluate("menus.size") == 1
            assert page.evaluate("window.menu") == current
            page.evaluate("handlers['power-focus-' + menu]()")
            assert page.evaluate("document.activeElement === document.querySelector('dialog button')")
            grid.focus()
            page.evaluate("handlers['power-cancel-' + menu]()")
            page.wait_for_function("!document.querySelector('dialog') && menus.size === 0")
            assert password.input_value() == "example-only"
        # Keep simulated native ownership while reloading a fresh JS document.
        before = page.evaluate("latest")
        page.reload()
        page.locator("input[type=email]").first.fill("local@example.test")
        password.fill("example-only")
        page.evaluate(bridge)
        page.evaluate("() => { const now = Date.now(); Date.now = () => now - 60000; }")
        password.press("Enter")
        grid.focus()
        page.wait_for_selector('dialog button[aria-keyshortcuts="Meta+."]')
        assert page.evaluate("latest") > before
        page.evaluate("handlers['power-cancel-' + menu]()")
        page.wait_for_function("!document.querySelector('dialog') && menus.size === 0")
        page.evaluate("window.rejectInstall = true")
        password.press("Enter")
        grid.focus()
        assert page.locator("dialog button").get_attribute("aria-keyshortcuts") is None
        page.locator("dialog button").click()
        assert not [url for url in posts if url.endswith("/user/emailLogin")]
        browser.close()


if __name__ == "__main__":
    main()
