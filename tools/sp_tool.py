#!/usr/bin/env python3
"""Shine Post: Be Your IDOL! translation toolchain.

Commands:
1. export       --raw <game_dir> --index <index.sqlite> --type <text|tex|mesh|mat|all> -o <out_dir> [--filter NAME]
2. import       --raw <game_dir> --index <index.sqlite> -i <path1> [path2 ...] -o <out_dir>
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from sp_core import Bundle, FormatError, Serialized, cmd_export, cmd_import, match_crc

__all__ = ["Bundle", "FormatError", "Serialized", "cmd_export", "cmd_import", "main", "match_crc"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    ex = sp.add_parser("export", help="Export text (CSV), textures (PNG), meshes (GLB), and/or materials (.mat.json)")
    ex.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    ex.add_argument("--index", type=Path, required=True, help="SQLite index cache path (auto-created/synced)")
    ex.add_argument("--type", required=True, help="Comma-separated export types (required): text, tex, mesh, mat, or all")
    ex.add_argument("-o", "--output", type=Path, required=True, help="Output directory (or .csv path when --type text)")
    ex.add_argument("--filter", default="", help="Substring filter on asset name or catalog address (for tex/mesh)")
    ex.add_argument("--with-tex", action="store_true", help="When exporting mesh, also save linked baseColor PNGs")
    ex.add_argument("--qtable", default="", help="Comma-separated Queen.Table names to include (for text)")
    ex.add_argument("--include-all-qtables", action="store_true", help="Include all Queen.Table assets with strings (for text)")
    ex.add_argument("--mb", default="", help="Comma-separated MonoBehaviour script names to include (for text)")
    ex.add_argument("--include-all-mbs", action="store_true", help="Include all schema-supported MonoBehaviour assets (for text)")
    ex.add_argument("--fresh", action="store_true", help="Do not merge existing translations from output CSV (for text)")
    ex.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    ex.add_argument("--rescan", action="store_true", help="Force full rescan of --raw into --index")

    b = sp.add_parser("import", help="Patch bundles/serialized files from unified inputs (-i) -> LayeredFS")
    b.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    b.add_argument("--index", type=Path, required=True, help="SQLite index cache path (auto-created/synced)")
    b.add_argument("-i", "--input", nargs="+", required=True, help="Files or directories (.csv, .png, .glb, .mat.json); comma-separated or multiple args")
    b.add_argument("--cache", type=Path, default=None, help="Optional JSON build cache path for incremental rebuilds")
    b.add_argument("-o", "--output", type=Path, required=True, help="Output LayeredFS directory")
    b.add_argument("--match-crc", choices=["both", "data", "file", "none"], default="both")
    b.add_argument("--not-check-pronoun", action="store_true")
    b.add_argument("--force", action="store_true")
    b.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    b.add_argument("--rescan", action="store_true", help="Force full rescan of --raw into --index")

    args = ap.parse_args()
    {"export": cmd_export, "import": cmd_import}[args.cmd](args)


if __name__ == "__main__":
    main()
