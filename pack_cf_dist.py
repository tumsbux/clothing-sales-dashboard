#!/usr/bin/env python3
"""Pack clean web-only assets into cf_dist/ for Cloudflare Pages (<25 MiB/file)."""
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, "cf_dist")

ALLOWED_EXTS = {
    ".html", ".htm", ".js", ".css", ".json", ".gz",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".woff", ".woff2",
}
SKIP_DIRS = {".git", ".github", "cf_dist", "cache", "scripts", "__pycache__", "node_modules"}
SKIP_FILES = {
    "db_config.json",
    "lost_product_data.json",
    "n8n_coupon_campaign_workflow.json",
    "package.json",
    "package-lock.json",
}

def main():
    if os.path.exists(DIST):
        shutil.rmtree(DIST)
    os.makedirs(DIST, exist_ok=True)

    count = 0
    max_mib = 0.0
    skipped = []
    for rd, dirs, fns in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in fns:
            if fn in SKIP_FILES:
                skipped.append(fn)
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext not in ALLOWED_EXTS:
                continue
            sp = os.path.join(rd, fn)
            rel = os.path.relpath(sp, ROOT)
            mb = os.path.getsize(sp) / 1048576
            if mb >= 25.0:
                print(f"ERROR: {rel} is {mb:.2f} MiB (>= 25 MiB CF Pages limit)", file=sys.stderr)
                sys.exit(1)
            dp = os.path.join(DIST, rel)
            os.makedirs(os.path.dirname(dp), exist_ok=True)
            shutil.copy2(sp, dp)
            count += 1
            max_mib = max(max_mib, mb)

    with open(os.path.join(DIST, "robots.txt"), "w", encoding="utf-8") as f:
        f.write("User-agent: *\nDisallow: /\n")
    with open(os.path.join(DIST, "_headers"), "w", encoding="utf-8") as f:
        f.write(
            "/*\n"
            "  X-Robots-Tag: noindex, nofollow\n"
            "  X-Frame-Options: DENY\n"
            "  X-Content-Type-Options: nosniff\n"
            "  Referrer-Policy: no-referrer\n\n"
            "/*.json\n"
            "  Cache-Control: no-store\n\n"
            "/*.json.gz\n"
            "  Content-Type: application/octet-stream\n"
            "  Cache-Control: no-store\n"
        )

    print(f"OK: cf_dist/ ready ({count} web files, max {max_mib:.2f} MiB < 25 MiB, skipped={skipped})")

if __name__ == "__main__":
    main()
