# Field Manual → HTML

Rebuilds the RMF Field Manual PDF as one scrollable HTML page, which the site
serves to signed-in readers at `/manual` (see `src/worker.js`).

The manual itself is never committed here: this repository is public. The
generated `manual.html` and the PDF live only in the private R2 bucket
`quantumshield-manual`.

## Regenerate

```bash
pip install pymupdf
python3 -I pdf2manual.py RMF_Authorization_Field_Manual.pdf template.html manual.html
```

Then in the Cloudflare dashboard, open **R2 → quantumshield-manual** and upload
`manual.html` (and the PDF as `manual.pdf`), replacing the old files.

The converter keys on the PDF's printed styles (fonts, sizes, colours, box
fills). A new edition laid out the same way converts as-is. If the layout
changes, adjust the constants at the top of `pdf2manual.py`.

## SIA guide (`/manual/sia`)

The Security Impact Analysis field guide and training is a standalone page,
also kept only in R2 (never committed). Upload it to the bucket as
`sia.html`. The Worker adds an "SIA" button to the manual's top bar and a link
at the top of its contents sidebar, so `manual.html` does not need rebuilding.

## Acronym dictionary (`/manual/acronyms`)

Upload `acronyms.html` to the same bucket. The Worker adds an "Acronyms"
button to the manual's top bar and a link under the SIA box in the sidebar.
