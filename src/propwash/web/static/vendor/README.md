# Vendored third-party code

Served as-is from `/static/vendor/`. The page loads nothing from other origins, so
these files are committed instead of pulled from a CDN at runtime. The JavaScript
files are byte-identical to the published npm packages (license headers intact);
only the file names differ where noted, so every file is served with a MIME type
browsers accept (`.js`, `.txt`).

| File | Package | Version | Upstream file | License | sha256 |
|---|---|---|---|---|---|
| `marked.esm.js` | [marked](https://github.com/markedjs/marked) | 18.0.13 | https://cdn.jsdelivr.net/npm/marked@18.0.13/lib/marked.esm.js | MIT | `2e70fea3ee49f98ab67ee395e5af51cc6bee4fafed15910da9ccb7f650df8014` |
| `marked.LICENSE.txt` | marked | 18.0.13 | https://cdn.jsdelivr.net/npm/marked@18.0.13/LICENSE | MIT | `8e3a3f82f59a60958f56ca08f445647c32a4733dc7ca6c2c46f6eb898471ab9c` |
| `purify.es.js` | [DOMPurify](https://github.com/cure53/DOMPurify) | 3.4.15 | https://cdn.jsdelivr.net/npm/dompurify@3.4.15/dist/purify.es.mjs | Apache-2.0 OR MPL-2.0 | `e7d8182ea0aae9daa46c3294a486067b3f4461bd18f8ca76e499c623e9bda6e3` |
| `dompurify.LICENSE.txt` | DOMPurify | 3.4.15 | https://cdn.jsdelivr.net/npm/dompurify@3.4.15/LICENSE | Apache-2.0 | `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30` |
| `dompurify.LICENSE-MPL.txt` | DOMPurify | 3.4.15 | https://cdn.jsdelivr.net/npm/dompurify@3.4.15/LICENSE-MPL | MPL-2.0 | `fab3dd6bdab226f1c08630b1dd917e11fcb4ec5e1e020e2c16f83a0a13863e85` |

The hashes match the ones jsDelivr publishes for those package files
(`https://data.jsdelivr.com/v1/packages/npm/<name>@<version>?structure=flat`, base64 there).

Check or update:

```bash
cd src/propwash/web/static/vendor
shasum -a 256 marked.esm.js purify.es.js
curl -sSfo marked.esm.js https://cdn.jsdelivr.net/npm/marked@<version>/lib/marked.esm.js
curl -sSfo purify.es.js https://cdn.jsdelivr.net/npm/dompurify@<version>/dist/purify.es.mjs
```

Both files end with a `sourceMappingURL` comment; the maps are not vendored, so a
browser's dev tools may log a 404 for them. That is harmless and only happens with
dev tools open.

After updating, run `node --test "tests/js/*.test.mjs"` (the markdown tests exercise
marked's renderer hooks, which have changed shape across major versions).
