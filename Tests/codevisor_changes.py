"""Twenty additive Swift changes. Each creates a source and a behavior test in one module pair."""

import json
import subprocess

REVISION = "aa674c0c1901a8006066dfe9f4a6510a1f476507"
# Production target, new type, expression, test input, expected output.
CASES = [
    (
        "StreamMarkdown",
        "HeadingMarkerDepth",
        'String(min(6, value.prefix { $0 == "#" }.count))',
        "#### Title",
        "4",
    ),
    (
        "CodevisorCore",
        "WorkspaceShortLabel",
        'String(value.split(separator: "/").last ?? "")',
        "/tmp/work/client",
        "client",
    ),
    (
        "CodevisorUI",
        "BadgeInitials",
        'String(value.split(separator: " ").prefix(2).compactMap { $0.first }).uppercased()',
        "charlie fox",
        "CF",
    ),
    (
        "CodevisorClient",
        "EndpointPathSuffix",
        'value.hasSuffix("/") ? String(value.dropLast()) : value',
        "api/v1/",
        "api/v1",
    ),
    (
        "TranscriptKit",
        "TranscriptPreviewPrefix",
        "String(value.prefix(8))",
        "a long transcript",
        "a long t",
    ),
    (
        "CodevisorCoreMac",
        "DesktopTitleStem",
        'String(value.split(separator: ".").first ?? "")',
        "window.swift",
        "window",
    ),
    (
        "CodevisorTheming",
        "NormalizedHexDigits",
        'String(value.drop(while: { $0 == "#" })).uppercased()',
        "#a2bc10",
        "A2BC10",
    ),
    ("CodevisorCore", "WorktreeOrdinalText", "String(value.suffix(2))", "agent-19", "19"),
    (
        "CodevisorUI",
        "LineCountCaption",
        'String(value.split(separator: "|").count)',
        "start|middle|end",
        "3",
    ),
    (
        "CodevisorProtocol",
        "ProtocolTagKey",
        'String(value.split(separator: ":").first ?? "").lowercased()',
        "RESULT:42",
        "result",
    ),
    (
        "CodevisorCloud",
        "CloudRegionGroup",
        'String(value.split(separator: "-").prefix(2).joined(separator: "-"))',
        "us-east-1",
        "us-east",
    ),
    ("CodevisorClient", "RetryAttemptText", "String(max(1, min(Int(value) ?? 1, 8)))", "12", "8"),
    (
        "Autocomplete",
        "CompletionStemText",
        'String(value.drop(while: { $0 == "@" }))',
        "@alice",
        "alice",
    ),
    (
        "CodevisorCore",
        "BranchTailName",
        'value.split(separator: "/").suffix(2).joined(separator: "/")',
        "origin/feature/colors",
        "feature/colors",
    ),
    (
        "CodevisorUI",
        "CompactTabCaption",
        'value.count > 5 ? String(value.prefix(4)) + "…" : value',
        "storybook",
        "stor…",
    ),
    (
        "ScreenSharingConnection",
        "PeerLabelKey",
        'value.lowercased().filter { $0 != " " }',
        "Remote Mac",
        "remotemac",
    ),
    (
        "CodeHighlighter",
        "GrammarIdentifierKey",
        'String(value.split(separator: ".").last ?? "").lowercased()',
        "App.SWIFT",
        "swift",
    ),
    (
        "CodevisorClient",
        "SessionSegmentCount",
        'String(value.split(separator: "/").count)',
        "room/a/b/c",
        "4",
    ),
    (
        "CodevisorCore",
        "CommandVerbName",
        'String(value.split(separator: " ").first ?? "")',
        "swift test",
        "swift",
    ),
    (
        "SimulatorPane",
        "SimulatorVersionLabel",
        'value.split(separator: ".").prefix(2).joined(separator: ".")',
        "27.2.1",
        "27.2",
    ),
]


def manifest(root):
    data = subprocess.check_output(
        [
            "xcrun",
            "swift",
            "package",
            "dump-package",
            "--package-path",
            str(root / "packages/swift"),
        ]
    )
    return json.loads(data)


def edit(root, index, package, second=False):
    module, name, expression, sample, expected = CASES[index - 1]
    targets = {t["name"]: t for t in package["targets"]}

    def folder(k):
        path = root / "packages/swift" / targets[k]["path"]
        if k == "CodeHighlighter":
            path = path / "Sources/CodeHighlighter"
        assert path.resolve().is_relative_to(root.resolve()) and path.is_dir()
        return path

    code = folder(module) / (name + ".swift")
    tests = folder(module + "Tests") / (name + "Tests.swift")
    if not second:
        assert not code.exists() and not tests.exists(), "Use a new disposable worktree"
    else:
        assert code.exists() and tests.exists()
        expression = "(" + expression + ') + "!"'
        expected += "!"

    def literal(s):
        return json.dumps(s, ensure_ascii=False)

    marker = f"PECKISH-WITNESS-{index:02d}-{'b' if second else 'a'}"
    code.write_text(f"""enum {name} {{
  static func resolve(_ value: String) -> String {{
    {expression}
  }}
}}
""")
    tests.write_text(f'''import Testing

@testable import {module}

struct {name}Tests {{
  @Test @MainActor
  func resolvesExample() {{
    let result = {name}.resolve({literal(sample)})
    #expect(result == {literal(expected)})
    print("{marker} " + result)
  }}
}}
''')
    return module, name, marker + " " + expected, [str(f.relative_to(root)) for f in (code, tests)]
