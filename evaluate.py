"""
Evaluation script to run predictions on all villages, score them, and generate visualizations.
"""

import os
import sys
from pathlib import Path
import numpy as np
import geopandas as gpd
import matplotlib.pyplot as plt

# Ensure bhume-starter-kit is in Python search path
sys.path.insert(0, str(Path(__file__).parent / 'bhume-starter-kit'))

import bhume
from bhume.score import score
from utils import load_village, load_truths

def generate_visualization(village_path, predictions, name):
    print(f"Generating visualization for {name}...")
    v_data = load_village(village_path)
    truths = load_truths(village_path)
    
    # Map predictions by plot_number for easy plotting
    preds_map = {str(p['plot_number']): p for p in predictions}
    
    # Plot subplots of example truths plots
    truth_pns = list(truths.index)
    num_truths = len(truth_pns)
    
    cols = min(3, num_truths)
    rows = (num_truths + cols - 1) // cols
    
    fig, axes = plt.subplots(rows, cols, figsize=(cols * 5, rows * 5), squeeze=False)
    
    for i, pn in enumerate(truth_pns):
        r_idx = i // cols
        c_idx = i % cols
        ax = axes[r_idx, c_idx]
        
        # Plot original boundary (red)
        orig_geom = v_data['plots'].loc[pn, 'geometry']
        gpd.GeoSeries([orig_geom]).plot(ax=ax, facecolor='none', edgecolor='red', linewidth=2, label='Original')
        
        # Plot predicted boundary (green)
        pred_geom = preds_map[pn]['geometry']
        gpd.GeoSeries([pred_geom]).plot(ax=ax, facecolor='none', edgecolor='green', linewidth=2, label='Predicted')
        
        # Plot truth boundary (blue)
        truth_geom = truths.loc[pn, 'geometry']
        gpd.GeoSeries([truth_geom]).plot(ax=ax, facecolor='none', edgecolor='blue', linewidth=2, label='Truth')
        
        ax.set_title(f"Plot {pn}")
        ax.axis('off')
        
    fig.legend(['Original (Red)', 'Predicted (Green)', 'Truth (Blue)'], loc='upper center', ncol=3, bbox_to_anchor=(0.5, 0.95))
    
    for i in range(num_truths, rows * cols):
        r_idx = i // cols
        c_idx = i % cols
        fig.delaxes(axes[r_idx, c_idx])
        
    fig.suptitle(f"{name} Boundary Comparisons (Truth Plots Subset)", fontsize=16)
    plt.tight_layout(rect=[0, 0, 1, 0.92])
    
    out_dir = Path("predictions") / name
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "visualization.png"
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"[OK] Saved visualization to {out_path}")

def main():
    # 1. Load village objects correctly
    village_v = bhume.load("bhume-starter-kit/data/Vadnerbhairav")
    village_m = bhume.load("bhume-starter-kit/data/Malatavadi")
    
    # 2. Load our predictions
    preds_v = gpd.read_file("predictions/Vadnerbhairav/predictions.geojson")
    preds_m = gpd.read_file("predictions/Malatavadi/predictions.geojson")
    
    # 3. Call score correctly
    result_v = score(preds_v, village_v)
    result_m = score(preds_m, village_m)
    
    # 4. Print raw results
    print("Vadnerbhairav raw scorecard:")
    for field, value in result_v.__dict__.items():
        print(f"  {field}: {value}")
        
    print("\nMalatavadi raw scorecard:")
    for field, value in result_m.__dict__.items():
        print(f"  {field}: {value}")
        
    # Generate visual verification plots
    def to_preds_list(preds_gdf):
        preds_list = []
        for idx, row in preds_gdf.iterrows():
            preds_list.append({
                'plot_number': str(row['plot_number']),
                'geometry': row['geometry']
            })
        return preds_list

    generate_visualization("bhume-starter-kit/data/Vadnerbhairav", to_preds_list(preds_v), "Vadnerbhairav")
    generate_visualization("bhume-starter-kit/data/Malatavadi", to_preds_list(preds_m), "Malatavadi")

if __name__ == '__main__':
    main()
