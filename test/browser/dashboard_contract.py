"""Load the version-pinned Dashboard bridge slice in memory, never vendor it."""
from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class DashboardContract:
    script: str
    sandbox: str
    referrer_policy: str


def load_dashboard_contract(path: Path) -> DashboardContract:
    """Only the original GET/POST dispatch and window-message helpers are needed.

    The extractor deliberately targets top-level declarations and branch boundaries
    of 4.30.3, rather than translating their bodies. Other bridge actions, Vue
    lifecycle, and live Dashboard context do not run in this fixture.
    """
    source = path.read_text(encoding="utf-8")

    def extract(pattern: str, label: str, text: str = source) -> str:
        found = re.search(pattern, text, re.MULTILINE | re.DOTALL)
        if not found:
            raise ValueError(f"Missing AstrBot 4.30.3 Dashboard contract: {label}")
        return found.group(1)

    def declaration(name: str) -> str:
        return extract(rf"^((?:const|let) {name} = (?:[^\n]*;$|.*?^\}};$))", name)

    attrs = extract(r"<iframe\b([^>]+)>", "iframe")
    sandbox = extract(r'\bsandbox="([^"]+)"', "sandbox", attrs)
    referrer_policy = extract(r'\breferrerpolicy="([^"]+)"', "referrer policy", attrs)
    # Check the actual attribute before using it; never accept a relaxed sandbox.
    if set(sandbox.split()) != {"allow-scripts", "allow-forms", "allow-downloads"}:
        raise ValueError("Unexpected AstrBot 4.30.3 iframe sandbox")

    handler = declaration("handleBridgeRequest")
    # Remove unrelated actions by dropping complete source ranges; preserve the
    # original validation, dispatch branches and catch without rewriting their text.
    begin = extract(r"\A(.*?)^    if \(action === \"chat:fill\"", "request prologue", handler)
    dispatch = extract(
        r'(^    if \(action === "api:get"\).*?)(?=^    if \(action === "files:upload"\))',
        "GET/POST dispatch",
        handler,
    )
    end = extract(r"(^    throw new Error\(`Unsupported plugin bridge action: .*\Z)", "request epilogue", handler)
    script = "\n".join([
        *(declaration(name) for name in (
            "BRIDGE_CHANNEL", "BRIDGE_TARGET_ORIGIN", "iframeMessageOrigin", "getIframeWindow", "postToIframe",
            "normalizePluginEndpoint", "buildPluginApiPath", "sendBridgeResponse", "getBridgeErrorMessage",
        )),
        begin + dispatch + end,
        declaration("handleWindowMessage"),
    ])
    return DashboardContract(script=script, sandbox=sandbox, referrer_policy=referrer_policy)
