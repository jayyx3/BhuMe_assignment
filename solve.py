"""
Main solver script to run final predictions for all villages, validate results, and output predictions.geojson files.
"""

import os
import sys
from pathlib import Path
import geopandas as gpd
import numpy as np

# Ensure bhume-starter-kit is in Python search path
sys.path.insert(0, str(Path(__file__).parent / 'bhume-starter-kit'))

# Import from bhume library
from bhume import write_predictions as bhume_write_predictions

# Import corrector & utils
from corrector import predict_smart
from utils import load_village, load_truths

def validate_predictions(predictions, name):
    """Validates predictions list of dicts to ensure correctness under the contract specifications.
    
    Raises ValueError if any prediction fails validation.
    """
    required_keys = {'plot_number', 'status', 'confidence', 'geometry'}
    
    for i, pred in enumerate(predictions):
        # 1. Check required keys exist
        missing_keys = required_keys - set(pred.keys())
        if missing_keys:
            raise ValueError(f"Plot prediction at index {i} is missing required keys: {missing_keys}")
            
        # 2. Check status is valid
        status = pred['status']
        if status not in ('corrected', 'flagged'):
            raise ValueError(f"Plot {pred['plot_number']} has invalid status: '{status}'. Must be 'corrected' or 'flagged'.")
            
        # 3. Check confidence is a float in [0.0, 1.0]
        conf = pred['confidence']
        if not isinstance(conf, (int, float)) or not (0.0 <= conf <= 1.0):
            raise ValueError(f"Plot {pred['plot_number']} has invalid confidence: {conf}. Must be between 0.0 and 1.0.")
            
        # 4. Check geometry is valid
        geom = pred['geometry']
        if geom is None or geom.is_empty:
            raise ValueError(f"Plot {pred['plot_number']} has empty or null geometry.")
        if not geom.is_valid:
            # Try to fix geometry
            pred['geometry'] = geom.buffer(0)
            if not pred['geometry'].is_valid or pred['geometry'].is_empty:
                raise ValueError(f"Plot {pred['plot_number']} has invalid geometry that could not be corrected.")

    print(f"Validation passed: {len(predictions)} predictions for {name}")

def run_village_pipeline(village_path, name):
    print(f"\n--------------------------------------------------")
    print(f"Starting pipeline for {name}...")
    print(f"--------------------------------------------------")
    
    # Step 1: Load data
    print("Loading datasets...")
    import bhume
    import rasterio
    
    village = bhume.load(village_path)
    truths = village.example_truths
    
    # Open datasets using rasterio for compatibility with predictor
    imagery = rasterio.open(village.imagery_path)
    boundaries = rasterio.open(village.boundaries_path) if village.boundaries_path else None
    
    v_data = {
        'plots': village.plots,
        'imagery': imagery,
        'boundaries': boundaries,
        'imagery_path': village.imagery_path,
        'boundaries_path': village.boundaries_path
    }
    
    # Step 2: Run predictions
    print(f"Running predict_smart on {len(v_data['plots'])} plots...")
    predictions = predict_smart(v_data, truths)
    
    # Step 3: Validate predictions
    print("Validating predictions...")
    img_success = sum(1 for p in predictions if p['status'] == 'corrected' and ('imagery' in p['method_note'].lower() or 'boundary' in p['method_note'].lower()))
    baseline_count = sum(1 for p in predictions if p['status'] == 'corrected' and 'global' in p['method_note'].lower())
    print(f"[{name}] Using method: predict_smart")
    print(f"[{name}] Image correction success count: {img_success}")
    print(f"[{name}] Baseline fallback count: {baseline_count}")
    validate_predictions(predictions, name)
    
    # Step 4: Write output files
    out_dir = Path("predictions") / name
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "predictions.geojson"
    
    print(f"Saving predictions to {out_path}...")
    preds_gdf = gpd.GeoDataFrame(predictions, crs='EPSG:4326')
    bhume_write_predictions(out_path, preds_gdf)
    
    # Step 5: Gather statistics for summary
    corrected_count = sum(1 for p in predictions if p['status'] == 'corrected')
    flagged_count = sum(1 for p in predictions if p['status'] == 'flagged')
    avg_conf = np.mean([p['confidence'] for p in predictions])
    
    return {
        'total_plots': len(predictions),
        'corrected': corrected_count,
        'flagged': flagged_count,
        'avg_confidence': avg_conf,
        'output_path': out_path
    }

def main():
    # Detect village paths
    paths_to_try = [
        ('bhume-starter-kit/data/Vadnerbhairav', 'bhume-starter-kit/data/Malatavadi'),
        ('Vadnerbhairav', 'Malatavadi'),
        ('../Vadnerbhairav', '../Malatavadi'),
    ]
    
    v_path = None
    m_path = None
    
    for vp, mp in paths_to_try:
        if os.path.exists(vp) and os.path.exists(mp):
            v_path = vp
            m_path = mp
            break
            
    if not v_path or not m_path:
        print("ERROR: Could not locate village directories Vadnerbhairav and Malatavadi.")
        sys.exit(1)
        
    # Run pipelines
    v_stats = run_village_pipeline(v_path, 'Vadnerbhairav')
    m_stats = run_village_pipeline(m_path, 'Malatavadi')
    
    # Print final summary
    print("\n==================================================")
    print("FINAL SUMMARY REPORT")
    print("==================================================")
    print("Vadnerbhairav:")
    print(f"  Plots Predicted:    {v_stats['total_plots']}")
    print(f"  Corrected:          {v_stats['corrected']}")
    print(f"  Flagged:            {v_stats['flagged']}")
    print(f"  Average Confidence: {v_stats['avg_confidence']:.4f}")
    print(f"  Output File:        {v_stats['output_path']}")
    print()
    print("Malatavadi:")
    print(f"  Plots Predicted:    {m_stats['total_plots']}")
    print(f"  Corrected:          {m_stats['corrected']}")
    print(f"  Flagged:            {m_stats['flagged']}")
    print(f"  Average Confidence: {m_stats['avg_confidence']:.4f}")
    print(f"  Output File:        {m_stats['output_path']}")
    print("==================================================")
    print("All tasks completed successfully!")

if __name__ == '__main__':
    main()
