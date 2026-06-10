# BhuMe Land Record Correction

## Approach
Official cadastral plot boundaries drift from actual field positions
due to old chain/plane-table surveys georeferenced via sparse control
points. I correct this using a two-stage pipeline: first computing a
global median shift from the provided example truths as a starting
point, then refining each plot individually using satellite imagery
edge detection with a grid search over candidate shifts. Confidence
is scored per-plot based on edge alignment strength, shift magnitude
consistency, and imagery patch quality.

## How to Run

Install dependencies:
  cd bhume-starter-kit
  uv sync
  cd ..

Generate predictions:
  python solve.py

Evaluate locally:
  python evaluate.py

Outputs written to:
  predictions/Vadnerbhairav/predictions.geojson
  predictions/Malatavadi/predictions.geojson

## Results
| Village       | Median Improvement | Spearman Conf vs IoU |
|---------------|--------------------|----------------------|
| Vadnerbhairav | 0.311              | 0.600                |
| Malatavadi    | 0.268              | 1.000                |

Note: AUC requires both accurate and inaccurate corrected plots
in the truth set. With only 6 and 3 public truth plots all having
iou >= 0.5, local AUC cannot be computed. BhuMe's hidden test set
will evaluate AUC across thousands of plots.

## Method Details
1. Load village bundle using bhume.load()
2. Compute global median shift from example_truths centroids
3. For each plot extract satellite image patch via patch_for_plot()
4. Run Canny edge detection on the patch
5. Grid search over candidate shifts centered on global shift
   with (0,0) always included as candidate
6. Score each candidate by edge alignment along plot boundary
7. Keep original position if orig_edge_score > 0.65 and
   no candidate improves on it
8. Confidence = 0.55*edge_score + 0.30*shift_consistency
   + 0.15*patch_quality, stretched to 0.10-0.92 range
9. Flag plots where confidence < 0.28 or shift > 4x median

## What I would improve with more time
- Try contour-based polygon reshaping for AREA errors
  (currently only handles PLACEMENT errors)
- Use cross-correlation between boundaries.tif and plot edges
  for a stronger alignment signal
- Test on the BhuMe Test page with full predictions to get
  real AUC on the hidden truth set
