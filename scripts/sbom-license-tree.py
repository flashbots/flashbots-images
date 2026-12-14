#!/usr/bin/env python3
"""
sbom-license-tree.py — the license tree of an image SBOM (the *.sbom.cdx.json
of shared/mkosi.postoutput.d/95-gen-sbom.sh, or any CycloneDX JSON):

  - the image, with every license in the SBOM
    - the components no other component depends on (the kernel, the Debian
      packages, the binaries, ...), each with the licenses of itself and of
      everything it depends on
      - its direct dependencies, the same way, and so on

With --top only the top-level components, each with its own licenses (not
those of its dependencies), under the image with theirs.  With --markdown the
same components as a table: component, version, license, and the link to its
source where the SBOM tells (a Debian package's copyright file, a package built
from git or from a release: its repository at the commit or tag).

A component already shown under the same top-level component is marked (*)
and not expanded again (dependency cycles too).  License expressions count as
their licenses: "(MIT OR Apache-2.0) AND Zlib" is MIT, Apache-2.0 and Zlib.

Usage:
    python3 sbom-license-tree.py [--top | --markdown] <sbom.cdx.json>
    python3 sbom-license-tree.py --self-test
"""

import json
import re
import sys
from urllib.parse import parse_qs, urlsplit

KINDS = {"deb": "Debian package", "file": "binary", "cargo": "Rust crate", "golang": "Go module",
         "generic": "source", "operating-system": "OS"}


def licenses(component):
    out = set()
    for entry in component.get("licenses", []):
        if "expression" in entry:
            out.update(t.strip() for t in re.split(r"[()]|\s+(?:AND|OR)\s+", entry["expression"]) if t.strip())
        else:
            out.add(entry["license"].get("id") or entry["license"].get("name", "unknown"))
    return out


def license_url(c):
    """the component's license file online, where the SBOM tells"""
    props = {p["name"]: p["value"] for p in c.get("properties", [])}
    # from the Debian archive (not a local .deb, as the kernel): its copyright file, by source package and version
    if any(r.get("type") == "distribution" and r["url"].startswith("https://snapshot.debian.org/")
           for r in c.get("externalReferences", [])):
        source = props.get("syft:metadata:source", c["name"])
        version = props.get("syft:metadata:sourceVersion", c["version"])  # with the epoch, or it's a 404
        return f"https://sources.debian.org/src/{source}/{version}/debian/copyright/"
    # built from git (make_git_package.sh, build_rust_package.sh, the kernel) or from a release:
    # the repository at the commit or tag
    vcs_url = parse_qs(urlsplit(c.get("purl", "")).query).get("vcs_url", [""])[0]
    m = re.fullmatch(r"git\+(https://(github|gitlab)\.com/[^@]+?)(?:\.git)?@([^@/]+)", vcs_url)
    if not m:
        return None
    repo, host, commit = m.groups()
    return f"{repo}/-/tree/{commit}" if host == "gitlab" else f"{repo}/tree/{commit}"


def cumulative(own, deps):
    """licenses of each component and all it depends on; the components of a cycle share them (Tarjan)"""
    index, low, stack, on_stack, cum = {}, {}, [], set(), {}

    def visit(v):
        index[v] = low[v] = len(index)
        stack.append(v)
        on_stack.add(v)
        for w in deps[v]:
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:  # v and what is above it on the stack are a cycle (or v alone)
            scc = []
            while not scc or scc[-1] != v:
                scc.append(stack.pop())
                on_stack.discard(scc[-1])
            s = set().union(*(own[w] for w in scc), *(cum[d] for w in scc for d in deps[w] if d in cum))
            for w in scc:
                cum[w] = s

    sys.setrecursionlimit(max(1000, 2 * len(deps) + 100))
    for v in deps:
        if v not in index:
            visit(v)
    return cum


def render(sbom, top=False, markdown=False):
    comps = {c["bom-ref"]: c for c in sbom["components"]}
    deps = {v: [] for v in comps}
    for d in sbom.get("dependencies", []):
        if d["ref"] in comps:
            deps[d["ref"]] = list(dict.fromkeys(deps[d["ref"]] + [w for w in d.get("dependsOn", []) if w in comps]))
    own = {v: licenses(c) for v, c in comps.items()}
    cum = own if top or markdown else cumulative(own, deps)

    def kind(v):
        purl = comps[v].get("purl", "")
        return purl[4:].split("/")[0] if purl.startswith("pkg:") else comps[v].get("type", "")

    def sort_key(v):
        return kind(v), comps[v].get("name", ""), comps[v].get("version", ""), v

    def label(v):
        c = comps[v]
        name = " ".join(x for x in (c.get("name", v), c.get("version")) if x)
        return f"[{kind(v)}] {name}: " + (", ".join(sorted(cum[v])) or "no license")

    # top level: what nothing depends on, then whatever only a cycle with no way in reaches
    depended = {w for ws in deps.values() for w in ws}
    roots, reached = [], set()
    for v in sorted(comps, key=lambda v: v in depended):
        if v not in reached:
            roots.append(v)
            todo = [v]
            while todo:
                w = todo.pop()
                if w not in reached:
                    reached.add(w)
                    todo.extend(deps[w])

    roots.sort(key=sort_key)
    if markdown:
        lines = ["| Component | Version | License | Source |", "|---|---|---|---|"]
        for v in roots:
            c, url = comps[v], license_url(comps[v])
            lic = ", ".join(sorted(own[v])) or "no license"
            cells = (f"`{c.get('name', v)}` ({KINDS.get(kind(v), kind(v))})", c.get("version", ""), lic, url or "")
            lines.append("| " + " | ".join(x.replace("|", "\\|") for x in cells) + " |")
        return lines

    meta = sbom.get("metadata", {}).get("component", {})
    lines = [" ".join(x for x in (meta.get("name", "image"), meta.get("version")) if x)
             + ": " + ", ".join(sorted(set().union(*(own[v] for v in (roots if top else own)))))]

    def walk(v, prefix, seen):
        kids = sorted(deps[v], key=sort_key)
        for i, w in enumerate(kids):
            last = i == len(kids) - 1
            repeated = w in seen and deps[w]  # (*) only where it hides something
            seen.add(w)
            lines.append(prefix + ("└── " if last else "├── ") + label(w) + (" (*)" if repeated else ""))
            if not repeated:
                walk(w, prefix + ("    " if last else "│   "), seen)

    for i, v in enumerate(roots):
        last = i == len(roots) - 1
        lines.append(("└── " if last else "├── ") + label(v))
        if not top:
            walk(v, "    " if last else "│   ", {v})
    return lines


def self_test():
    sbom = {
        "metadata": {"component": {"name": "img", "version": "1"}},
        "components": [
            {"bom-ref": "a", "purl": "pkg:deb/debian/a@1", "name": "a", "version": "1",
             "licenses": [{"license": {"id": "MIT"}}],
             "externalReferences": [{"type": "distribution",
                                     "url": "https://snapshot.debian.org/archive/debian/20260101T000000Z/pool/main/a/a-src/a_1_amd64.deb"}],
             "properties": [{"name": "syft:metadata:source", "value": "a-src"},
                            {"name": "syft:metadata:sourceVersion", "value": "1:1-1"}]},
            {"bom-ref": "b", "purl": "pkg:cargo/b@2", "name": "b", "version": "2",
             "licenses": [{"expression": "(Apache-2.0 OR MIT) AND Zlib"}]},
            {"bom-ref": "c", "purl": "pkg:cargo/c@3", "name": "c", "version": "3",
             "licenses": [{"license": {"name": "GPL-2.0-only"}}]},
            {"bom-ref": "d", "type": "file", "name": "/usr/bin/d", "licenses": [{"license": {"id": "ISC"}}]},
            {"bom-ref": "e", "purl": "pkg:golang/e", "name": "e"},
            {"bom-ref": "f", "purl": "pkg:generic/o/f@v1?arch=amd64&vcs_url=git%2Bhttps%3A%2F%2Fgithub.com%2Fo%2Ff.git%40"
             + "0" * 40, "name": "o/f", "version": "v1", "licenses": [{"expression": "Apache-2.0"}]},
        ],
        # b and c are a cycle under a; d and e are a cycle nothing depends on
        "dependencies": [{"ref": "a", "dependsOn": ["b", "missing"]}, {"ref": "b", "dependsOn": ["c"]},
                         {"ref": "c", "dependsOn": ["b"]}, {"ref": "d", "dependsOn": ["e"]},
                         {"ref": "e", "dependsOn": ["d"]}],
    }
    want = """\
img 1: Apache-2.0, GPL-2.0-only, ISC, MIT, Zlib
├── [deb] a 1: Apache-2.0, GPL-2.0-only, MIT, Zlib
│   └── [cargo] b 2: Apache-2.0, GPL-2.0-only, MIT, Zlib
│       └── [cargo] c 3: Apache-2.0, GPL-2.0-only, MIT, Zlib
│           └── [cargo] b 2: Apache-2.0, GPL-2.0-only, MIT, Zlib (*)
├── [file] /usr/bin/d: ISC
│   └── [golang] e: ISC
│       └── [file] /usr/bin/d: ISC (*)
└── [generic] o/f v1: Apache-2.0"""
    got = "\n".join(render(sbom))
    assert got == want, got
    want = """\
img 1: Apache-2.0, ISC, MIT
├── [deb] a 1: MIT
├── [file] /usr/bin/d: ISC
└── [generic] o/f v1: Apache-2.0"""
    got = "\n".join(render(sbom, top=True))
    assert got == want, got
    want = f"""\
| Component | Version | License | Source |
|---|---|---|---|
| `a` (Debian package) | 1 | MIT | https://sources.debian.org/src/a-src/1:1-1/debian/copyright/ |
| `/usr/bin/d` (binary) |  | ISC |  |
| `o/f` (source) | v1 | Apache-2.0 | https://github.com/o/f/tree/{"0" * 40} |"""
    got = "\n".join(render(sbom, markdown=True))
    assert got == want, got
    sha = "0" * 40
    got = license_url({"purl": f"pkg:generic/cryptsetup/cryptsetup@v2?vcs_url=git%2Bhttps%3A%2F%2Fgitlab.com%2Fcryptsetup%2Fcryptsetup%40{sha}"})
    assert got == f"https://gitlab.com/cryptsetup/cryptsetup/-/tree/{sha}", got
    print("ok")


if __name__ == "__main__":
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    files = [a for a in sys.argv[1:] if not a.startswith("--")]
    if flags == {"--self-test"} and not files:
        self_test()
    elif len(files) == 1 and flags <= {"--top", "--markdown"}:
        with open(files[0]) as f:
            print("\n".join(render(json.load(f), "--top" in flags, "--markdown" in flags)))
    else:
        sys.exit(__doc__.strip())
