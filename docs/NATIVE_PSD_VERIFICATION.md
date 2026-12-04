# Native PSD verification

## Colleague review without Python

Status: **accepted**, based on the user's confirmation: “Everything is good. Confirmed by our
Graphic Designer”. No returned edited files or exact Photoshop version were supplied. This
records the completed manual review, not an automated Photoshop 27.8 test result.

The user selected a manual review on a colleague's Photoshop installation. Generate the package
from this checkout with `uv run python scripts/create_psd_review.py output/psd-review` (use an
empty output folder). Share `PSD-Review-Pack.zip`: it contains the PSD, clean PNG reference,
safe-zone reference, checklist, and a machine-readable inventory. It contains synthetic artwork
only and requires no access to the development environment.

For future reviews, request an edited PSD and PNG, the Photoshop version, and any repair/font/
layout warnings so issues can be reproduced. The six labeled checks cover rich Type, gradient Type spans, a cropped RGBA
image, native vectors, unequal scaling with an editable source stroke, and independently editable
multicolor icon instances. There is also a hidden-text check and explicit guide positions.
Inspect any returned files before claiming direct artifact verification. The current manual
acceptance is user-reported; it does not claim that the automated Photoshop 27.8 gate has run.

## Automated Photoshop 27.8 gate

The implementation and independent Photopea checks are complete enough to run the Adobe gate.
The automated gate has not run here: the development host has no registered Photoshop COM
server. Use an idle Windows verification host with licensed Adobe Photoshop **27.8**, Python
3.12 or newer, and `uv`. The tests start and quit Photoshop and refuse to use an existing
designer session.

From this checkout (or an extracted verification bundle), run:

```powershell
uv sync --locked --dev
$env:IMAGE_EDITOR_RUN_NATIVE_PHOTOSHOP_TEST = '1'
uv run pytest tests/test_photoshop_27_compatibility.py --basetemp=.pytest-native -q
Remove-Item Env:\IMAGE_EDITOR_RUN_NATIVE_PHOTOSHOP_TEST
```

Acceptance requires **2 passed, 0 skipped**. A missing opt-in, running Photoshop process, wrong
Photoshop version, repair dialog, or skipped test does not prove acceptance. Share the complete
test output if a gate fails.

The gates create synthetic fixtures and check:

- PSD canvas, layer presence and opening without repair.
- Solid Type identity, editable characters and changed rendered pixels.
- Vector shape identity and native geometry resizing.
- An unevenly scaled editable vector source, preserving its 4-pixel stroke and outer transform.
- Gradient Type identity and retained layer effects after changing the characters.
- An editable raster Smart Object, its crop and source masks, clipped Levels and Hue/Saturation,
  and changing the Drop Shadow in Photoshop before saving and reopening the PSD.
- Safe-zone guide count, native PSD save, and before/after PNG rendering.

Artifacts remain in `.pytest-native/` for visual inspection. The gate verifies representative
settings for all exported layer kinds; it is not a claim that every possible font or arbitrary
third-party SVG feature is supported. Matching fonts are required for faithful text editing.
Mixed-gradient paragraphs intentionally use independently editable spans. They retain the
exported layout but do not reflow together, and long replacements can require canvas/layout edits.
