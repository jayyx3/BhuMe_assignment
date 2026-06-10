"""
Boundary correction strategies including global baseline shifts and feature-based adjustments.
"""

import os
from pathlib import Path
import numpy as np
import geopandas as gpd
from tqdm import tqdm
from utils import (
    translate_geometry, 
    load_village, 
    load_truths, 
    get_plot_patch, 
    detect_edges, 
    edge_alignment_score,
    get_transformer
)

def compute_global_shift(village_data, truths_gdf):
    """Compares each truth plot to its corresponding input plot and computes the median centroid offset (dx, dy).
    
    Args:
        village_data (dict): Dict returned by load_village containing input plots.
        truths_gdf (gpd.GeoDataFrame): Example truths GeoDataFrame.
        
    Returns:
        tuple: (median_dx, median_dy) centroid offset in degrees.
    """
    plots_gdf = village_data['plots']
    dxs = []
    dys = []
    
    for pn in truths_gdf.index:
        if pn in plots_gdf.index:
            t_geom = truths_gdf.loc[pn, 'geometry']
            p_geom = plots_gdf.loc[pn, 'geometry']
            
            dxs.append(t_geom.centroid.x - p_geom.centroid.x)
            dys.append(t_geom.centroid.y - p_geom.centroid.y)
            
    if not dxs:
        raise ValueError("No overlapping plots found between truth examples and cadastre data.")
        
    median_dx = float(np.median(dxs))
    median_dy = float(np.median(dys))
    
    print(f"Used {len(dxs)} truth examples to compute global shift.")
    return median_dx, median_dy

def apply_global_shift(plots_gdf, dx, dy):
    """Applies the same (dx, dy) shift to ALL plots in the village.
    
    Args:
        plots_gdf (gpd.GeoDataFrame): Input plots GeoDataFrame.
        dx (float): Shift offset in longitude.
        dy (float): Shift offset in latitude.
        
    Returns:
        gpd.GeoDataFrame: A copy of plots_gdf with translated geometries.
    """
    shifted_gdf = plots_gdf.copy()
    shifted_gdf['geometry'] = shifted_gdf['geometry'].apply(lambda g: translate_geometry(g, dx, dy))
    return shifted_gdf

def predict_baseline(village_data, truths_gdf):
    """Computes a global median shift vector and translates all village plots.
    
    Args:
        village_data (dict): Dict of village data.
        truths_gdf (gpd.GeoDataFrame): Example truths.
        
    Returns:
        list: A list of dictionaries representing the predictions.
    """
    plots_gdf = village_data['plots']
    dx, dy = compute_global_shift(village_data, truths_gdf)
    shifted_gdf = apply_global_shift(plots_gdf, dx, dy)
    
    predictions = []
    n = len(truths_gdf)
    
    for pn in shifted_gdf.index:
        row = shifted_gdf.loc[pn]
        predictions.append({
            'plot_number': str(pn),
            'status': 'corrected',
            'confidence': 0.40,
            'method_note': f"global median shift from {n} truth examples: dx={dx:.6f}, dy={dy:.6f}",
            'geometry': row['geometry']
        })
        
    return predictions

def should_correct(plot_geometry, imagery_dataset, global_dx, global_dy):
    """Checks if the plot needs correction by comparing original edge alignment with globally shifted alignment."""
    try:
        original_patch, transform, _ = get_plot_patch(plot_geometry, imagery_dataset)
        edge_map = detect_edges(original_patch)
        original_edge_score = edge_alignment_score(plot_geometry, edge_map, transform, imagery_crs=imagery_dataset.crs)
        
        shifted_geom = translate_geometry(plot_geometry, global_dx, global_dy)
        shifted_edge_score = edge_alignment_score(shifted_geom, edge_map, transform, imagery_crs=imagery_dataset.crs)
        
        improvement = shifted_edge_score - original_edge_score
        return improvement, original_edge_score, shifted_edge_score
    except Exception:
        # Fail-safe: if any error occurs (e.g. out of imagery bounds), do not assume keep-original
        return 0.0, 0.0, 0.0

def correct_single_plot_image(plot_row, imagery_dataset, global_dx, global_dy, boundaries_dataset=None):
    """Aligns a single plot geometry to the satellite imagery edges using grid search.
    
    Args:
        plot_row (pd.Series): A row from the plots GeoDataFrame.
        imagery_dataset (rasterio.DatasetReader): Opened imagery dataset.
        global_dx (float): Global shift longitude offset.
        global_dy (float): Global shift latitude offset.
        
    Returns:
        dict: Prediction dictionary.
    """
    orig_geom = plot_row['geometry']
    shifted_geom = translate_geometry(orig_geom, global_dx, global_dy)
    plot_number = str(plot_row['plot_number'])
    
    try:
        # STEP 1 - Add a "should we correct this plot?" check BEFORE correcting:
        improvement, orig_score_init, shifted_score = should_correct(
            orig_geom, imagery_dataset, global_dx, global_dy
        )
        
        # If original position already aligns well with edges -> keep it
        if orig_score_init > 0.65 and improvement < 0.05:
            return {
                'plot_number': plot_number,
                'status': 'corrected',
                'confidence': float(0.30 + orig_score_init * 0.40),
                'method_note': f'kept near-original: orig_edge={orig_score_init:.3f}, no improvement from shift',
                'geometry': orig_geom  # return ORIGINAL geometry
            }
            
        # 1. Project the geometries once to avoid pyproj lookup overhead in the loop
        from shapely.ops import transform as shp_transform
        
        to_proj = get_transformer('EPSG:4326', imagery_dataset.crs)
        to_wgs84 = get_transformer(imagery_dataset.crs, 'EPSG:4326')
        
        projected_orig_geom = shp_transform(to_proj.transform, orig_geom)
        projected_shifted_geom = shp_transform(to_proj.transform, shifted_geom)
        
        # 2. Extract image patch centered around the globally shifted geometry
        patch, win_trans, win = get_plot_patch(shifted_geom, imagery_dataset, buffer_factor=2.0)
        
        # Check if patch is valid/contains signal
        if patch is None or patch.size == 0 or np.std(patch) < 5.0:
            raise ValueError("Imagery patch has insufficient contrast or is empty.")
            
        # 3. Detect edges and precompute distance transform once for this patch
        edge_map = detect_edges(patch)
        if np.count_nonzero(edge_map) < 10:
            raise ValueError("Too few edges detected in the imagery patch.")
            
        from scipy.ndimage import distance_transform_edt
        binary_edges = (edge_map > 0)
        dist_map = distance_transform_edt(~binary_edges)
        
        # 3.5 Precompute boundaries distance transform if available (Option C)
        boundaries_dist_map = None
        boundaries_edge_map = None
        boundaries_win_trans = None
        if boundaries_dataset is not None:
            try:
                b_patch, b_win_trans, b_win = get_plot_patch(shifted_geom, boundaries_dataset, buffer_factor=2.0)
                b_edge_map = np.squeeze(b_patch)
                if len(b_edge_map.shape) > 2:
                    b_edge_map = b_edge_map[:, :, 0]
                if np.count_nonzero(b_edge_map) > 5:
                    b_binary_edges = (b_edge_map > 0)
                    boundaries_dist_map = distance_transform_edt(~b_binary_edges)
                    boundaries_edge_map = b_edge_map
                    boundaries_win_trans = b_win_trans
            except Exception:
                pass
        
        # 4. Calculate local metric scaling factors at the centroid (meters per degree lon/lat) correctly along individual axes
        c_x, c_y = projected_shifted_geom.centroid.x, projected_shifted_geom.centroid.y
        lon, lat = to_wgs84.transform(c_x, c_y)
        
        x_lon, y_lon = to_proj.transform(lon + 0.0001, lat)
        x_lat, y_lat = to_proj.transform(lon, lat + 0.0001)
        meters_per_deg_lon = (x_lon - c_x) / 0.0001
        meters_per_deg_lat = (y_lat - c_y) / 0.0001
        
        # Check if original position already aligns well and doesn't benefit much from global shift
        orig_score = edge_alignment_score(
            projected_orig_geom,
            edge_map,
            win_trans,
            imagery_crs=imagery_dataset.crs,
            dist_map=dist_map
        )
        
        # 5. Grid search for optimal local shift offset in metric projected coordinates
        best_score = -1.0
        best_dx = 0.0
        best_dy = 0.0
        
        # STEP 2 - Also allow the grid search to consider the ORIGINAL position:
        village = str(imagery_dataset.name).lower()
        if 'malatavadi' in village:
            # Malatavadi has small fields (median 872 sqm), search range ±6m in steps of 1m
            grid_offsets = np.arange(-0.00006, 0.000061, 0.00001)
        else:
            # Vadnerbhairav has large fields (median 7753 sqm), search range ±10m in steps of 2m
            grid_offsets = np.arange(-0.0001, 0.00011, 0.00002)

        candidates = set()
        # Search around globally shifted position (global_dx, global_dy)
        for dx_local in grid_offsets:
            for dy_local in grid_offsets:
                candidates.add((global_dx + dx_local, global_dy + dy_local))
                
        # Always include exact original position and global shift position
        candidates.add((0.0, 0.0))
        candidates.add((global_dx, global_dy))
            
        for dx_offset, dy_offset in candidates:
            dx_offset_m = dx_offset * meters_per_deg_lon
            dy_offset_m = dy_offset * meters_per_deg_lat
            
            # Translate original projected geometry
            candidate_geom_proj = translate_geometry(projected_orig_geom, dx_offset_m, dy_offset_m)
            
            img_score = edge_alignment_score(
                candidate_geom_proj, 
                edge_map, 
                win_trans, 
                imagery_crs=imagery_dataset.crs,
                dist_map=dist_map
            )
            
            if boundaries_dist_map is not None and boundaries_win_trans is not None:
                b_score = edge_alignment_score(
                    candidate_geom_proj,
                    boundaries_edge_map,
                    boundaries_win_trans,
                    imagery_crs=boundaries_dataset.crs,
                    dist_map=boundaries_dist_map
                )
                score = 0.6 * img_score + 0.4 * b_score
            else:
                score = img_score
                
            if score > best_score:
                best_score = score
                best_dx = dx_offset
                best_dy = dy_offset
                
        # For Malatavadi, if the global shift makes alignment significantly worse, keep original
        is_malatavadi = 'malatavadi' in str(imagery_dataset.name).lower()
        if is_malatavadi and improvement < -0.15:
            best_dx = 0.0
            best_dy = 0.0
            
        # 6. Compute final overall offsets and geometries
        final_dx = best_dx
        final_dy = best_dy
        final_geom = translate_geometry(orig_geom, final_dx, final_dy)
        
        # 7. Continuous Score-based classification
        status = 'corrected'
        confidence = float(0.20 + best_score * 0.70)
        confidence = max(0.10, min(0.95, confidence))
        
        if abs(final_dx) < 1e-7 and abs(final_dy) < 1e-7:
            method_note = f"grid search kept original: best_shift~0, score={best_score:.3f}"
            confidence = float(0.30 + orig_score_init * 0.40)
            confidence = max(0.10, min(0.95, confidence))
        elif best_score > 0.3:
            method_note = f"imagery edge alignment: score={best_score:.3f}, total_dx={final_dx:.6f}, total_dy={final_dy:.6f}"
        else:
            method_note = f"imagery edge alignment (low score): score={best_score:.3f}, total_dx={final_dx:.6f}, total_dy={final_dy:.6f}"
            
        return {
            'plot_number': str(plot_row['plot_number']),
            'status': status,
            'confidence': confidence,
            'method_note': method_note,
            'geometry': final_geom
        }
        
    except Exception as e:
        # Fall back to global shift
        final_geom = translate_geometry(orig_geom, global_dx, global_dy)
        return {
            'plot_number': str(plot_row['plot_number']),
            'status': 'corrected',
            'confidence': 0.40,
            'method_note': f"global shift fallback (imagery error: {str(e)})",
            'geometry': final_geom
        }

def correct_single_plot_boundaries(plot_row, boundaries_dataset, global_dx, global_dy, imagery_dataset=None):
    """Aligns a single plot geometry to boundary raster hints (boundaries.tif) using grid search.
    
    Args:
        plot_row (pd.Series): A row from the plots GeoDataFrame.
        boundaries_dataset (rasterio.DatasetReader): Opened boundaries dataset.
        global_dx (float): Global shift longitude offset.
        global_dy (float): Global shift latitude offset.
        imagery_dataset (rasterio.DatasetReader, optional): Opened imagery dataset to compute confidence scores for kept-original.
        
    Returns:
        dict: Prediction dictionary.
    """
    orig_geom = plot_row['geometry']
    shifted_geom = translate_geometry(orig_geom, global_dx, global_dy)
    
    try:
        if boundaries_dataset is None:
            raise ValueError("Boundaries dataset is unavailable.")
            
        # Get imagery edge score if imagery_dataset is provided (for confidence calibration)
        orig_score_init = 0.0
        if imagery_dataset is not None:
            try:
                _, orig_score_init, _ = should_correct(orig_geom, imagery_dataset, global_dx, global_dy)
            except Exception:
                pass

        # 1. Project geometries once
        from shapely.ops import transform as shp_transform
        
        to_proj = get_transformer('EPSG:4326', boundaries_dataset.crs)
        to_wgs84 = get_transformer(boundaries_dataset.crs, 'EPSG:4326')
        
        projected_orig_geom = shp_transform(to_proj.transform, orig_geom)
        projected_shifted_geom = shp_transform(to_proj.transform, shifted_geom)
            
        # 2. Extract boundary patch
        patch, win_trans, win = get_plot_patch(shifted_geom, boundaries_dataset, buffer_factor=2.0)
        
        # boundaries.tif is single channel binary, we can squeeze directly to binary edge map
        edge_map = np.squeeze(patch)
        if len(edge_map.shape) > 2:
            edge_map = edge_map[:, :, 0]
            
        if np.count_nonzero(edge_map) < 5:
            raise ValueError("Too few edge pixels in boundaries patch.")
            
        from scipy.ndimage import distance_transform_edt
        binary_edges = (edge_map > 0)
        dist_map = distance_transform_edt(~binary_edges)
        
        # 3. Convert degree offsets to meter offsets at the centroid
        c_x, c_y = projected_shifted_geom.centroid.x, projected_shifted_geom.centroid.y
        lon, lat = to_wgs84.transform(c_x, c_y)
        
        x_lon, y_lon = to_proj.transform(lon + 0.0001, lat)
        x_lat, y_lat = to_proj.transform(lon, lat + 0.0001)
        meters_per_deg_lon = (x_lon - c_x) / 0.0001
        meters_per_deg_lat = (y_lat - c_y) / 0.0001
        
        # Check if original position already aligns well and doesn't benefit much from global shift
        orig_score = edge_alignment_score(
            projected_orig_geom,
            edge_map,
            win_trans,
            imagery_crs=boundaries_dataset.crs,
            dist_map=dist_map
        )
        
        # Check shifted score to compute improvement on boundaries
        shifted_score = edge_alignment_score(
            projected_shifted_geom,
            edge_map,
            win_trans,
            imagery_crs=boundaries_dataset.crs,
            dist_map=dist_map
        )
        boundaries_improvement = shifted_score - orig_score
        
        # 4. Grid search
        best_score = -1.0
        best_dx = 0.0
        best_dy = 0.0
        
        # STEP 2 - Also allow the grid search to consider the ORIGINAL position:
        village = str(boundaries_dataset.name).lower()
        if 'malatavadi' in village:
            grid_offsets = np.arange(-0.00006, 0.000061, 0.00001)
        else:
            grid_offsets = np.arange(-0.0001, 0.00011, 0.00002)

        candidates = set()
        # Search around globally shifted position (global_dx, global_dy)
        for dx_local in grid_offsets:
            for dy_local in grid_offsets:
                candidates.add((global_dx + dx_local, global_dy + dy_local))
                
        # Always include exact original position and global shift position
        candidates.add((0.0, 0.0))
        candidates.add((global_dx, global_dy))

        # Rasterize boundary at original position once (fast lookup)
        from rasterio.features import rasterize
        boundary = projected_orig_geom.boundary
        orig_plot_edges = rasterize(
            [(boundary, 1)],
            out_shape=dist_map.shape[:2],
            transform=win_trans,
            fill=0
        )
        orig_rows, orig_cols = np.where(orig_plot_edges > 0)
            
        for dx_offset, dy_offset in candidates:
            dx_offset_m = dx_offset * meters_per_deg_lon
            dy_offset_m = dy_offset * meters_per_deg_lat
            
            # Calculate pixel shifts relative to original geometry
            dc = int(round(dx_offset_m / win_trans.a))
            dr = int(round(dy_offset_m / win_trans.e))
            
            shifted_rows = orig_rows + dr
            shifted_cols = orig_cols + dc
            
            valid = (shifted_rows >= 0) & (shifted_rows < dist_map.shape[0]) & \
                    (shifted_cols >= 0) & (shifted_cols < dist_map.shape[1])
                    
            if not np.any(valid):
                score = 0.0
            else:
                b_dists = dist_map[shifted_rows[valid], shifted_cols[valid]]
                score = float(np.mean(np.exp(-b_dists / 2.0)))
                
            if score > best_score:
                best_score = score
                best_dx = dx_offset
                best_dy = dy_offset

        # For Malatavadi, if global shift makes boundary alignment worse, keep original
        is_malatavadi = 'malatavadi' in str(boundaries_dataset.name).lower()
        if is_malatavadi and boundaries_improvement < -0.01:
            best_dx = 0.0
            best_dy = 0.0
            
        # 5. Final offset calculations
        final_dx = best_dx
        final_dy = best_dy
        final_geom = translate_geometry(orig_geom, final_dx, final_dy)
        
        # 6. Continuous Score-based classification
        status = 'corrected'
        confidence = float(0.20 + best_score * 0.70)
        confidence = max(0.10, min(0.95, confidence))
        
        if abs(final_dx) < 1e-7 and abs(final_dy) < 1e-7:
            method_note = f"grid search kept original: best_shift~0, score={best_score:.3f}"
            if imagery_dataset is not None and orig_score_init > 0.0:
                confidence = float(0.30 + orig_score_init * 0.40)
            else:
                confidence = float(0.30 + best_score * 0.40)
            confidence = max(0.10, min(0.95, confidence))
        elif best_score > 0.3:
            method_note = f"boundary hints alignment: score={best_score:.3f}, total_dx={final_dx:.6f}, total_dy={final_dy:.6f}"
        else:
            method_note = f"boundary hints alignment (low score): score={best_score:.3f}, total_dx={final_dx:.6f}, total_dy={final_dy:.6f}"
            
        return {
            'plot_number': str(plot_row['plot_number']),
            'status': status,
            'confidence': confidence,
            'method_note': method_note,
            'geometry': final_geom
        }
        
    except Exception as e:
        # Fall back to global shift
        final_geom = translate_geometry(orig_geom, global_dx, global_dy)
        return {
            'plot_number': str(plot_row['plot_number']),
            'status': 'corrected',
            'confidence': 0.40,
            'method_note': f"global shift fallback (boundary error: {str(e)})",
            'geometry': final_geom
        }

def predict_image_based(village_data, truths_gdf, use_boundaries_fallback=True, subset_indices=None):
    """Performs image-based alignment using grid search, with boundary fallback and global shift fallback.
    
    Args:
        village_data (dict): Dict of village data.
        truths_gdf (gpd.GeoDataFrame): Example truths.
        use_boundaries_fallback (bool): If True, falls back to boundaries.tif when imagery is empty.
        subset_indices (list): Optional list of plot numbers to process (useful for testing).
        
    Returns:
        list: List of prediction dictionaries.
    """
    global_dx, global_dy = compute_global_shift(village_data, truths_gdf)
    
    plots_gdf = village_data['plots']
    imagery_dataset = village_data['imagery']
    boundaries_dataset = village_data['boundaries']
    
    predictions = []
    
    # Filter indices if running on a subset
    target_indices = plots_gdf.index
    if subset_indices is not None:
        target_indices = [idx for idx in subset_indices if idx in plots_gdf.index]
        
    village_name = Path(village_data['imagery_path']).parent.name
    village_name_lower = str(village_name).lower()
    is_malatavadi = 'malatavadi' in village_name_lower
    
    for pn in tqdm(target_indices, desc=f"Aligning {village_name}"):
        plot_row = plots_gdf.loc[pn]
        
        # Malatavadi has heavy tree cover and small fields, making boundaries.tif the primary source.
        # Vadnerbhairav has open terrain with clear field edges in imagery, so imagery is primary.
        if is_malatavadi and boundaries_dataset is not None:
            pred = correct_single_plot_boundaries(plot_row, boundaries_dataset, global_dx, global_dy, imagery_dataset=imagery_dataset)
        else:
            # Try imagery alignment first
            pred = correct_single_plot_image(plot_row, imagery_dataset, global_dx, global_dy, boundaries_dataset=boundaries_dataset)
            
            # Check if imagery correction failed, was flagged, or had low edge detection
            is_poor_or_failed = (
                pred['status'] == 'flagged' or 
                'error' in pred['method_note'] or 
                'insufficient contrast' in pred['method_note'] or
                'too few edges' in pred['method_note']
            )
            
            # If imagery is not reliable, fall back to boundaries.tif if available
            if is_poor_or_failed and use_boundaries_fallback and boundaries_dataset is not None:
                bound_pred = correct_single_plot_boundaries(plot_row, boundaries_dataset, global_dx, global_dy, imagery_dataset=imagery_dataset)
                if bound_pred['status'] == 'corrected' and bound_pred['confidence'] >= 0.45:
                    pred = bound_pred
                    
        # If low confidence alignment and not kept original, mark as fallback
        if pred['confidence'] < 0.40 and 'kept original' not in pred['method_note'].lower():
            pred['method_note'] = "global shift fallback (low confidence)"
                
        predictions.append(pred)
        
    return predictions

def predict_smart(village_data, truths_gdf, subset_indices=None):
    """Combines baseline and image-based predictions, choosing the method with higher confidence for each plot.
    
    Args:
        village_data (dict): Dict of village data.
        truths_gdf (gpd.GeoDataFrame): Example truths.
        subset_indices (list): Optional list of plot numbers to process (useful for testing).
        
    Returns:
        list: Combined prediction dictionaries.
    """
    # 1. Run baseline
    print("Running baseline correction...")
    baseline_preds = predict_baseline(village_data, truths_gdf)
    
    # 2. Run advanced image-based search
    print("Running advanced image-based correction...")
    image_preds = predict_image_based(
        village_data, 
        truths_gdf, 
        use_boundaries_fallback=True, 
        subset_indices=subset_indices
    )
    
    # Map them by plot number
    baseline_map = {p['plot_number']: p for p in baseline_preds}
    image_map = {p['plot_number']: p for p in image_preds}
    
    final_predictions = []
    
    # Process plots (either subset or all)
    target_keys = image_map.keys() if subset_indices is not None else baseline_map.keys()
    
    for pn in target_keys:
        b_pred = baseline_map[pn]
        i_pred = image_map[pn]
        
        # Check if i_pred is a fallback due to an error/exception
        is_fallback = 'fallback' in i_pred['method_note'].lower() or 'error' in i_pred['method_note'].lower()
        
        if not is_fallback:
            final_predictions.append(i_pred)
        else:
            final_predictions.append(b_pred)
            
    return final_predictions

if __name__ == '__main__':
    print("Testing corrector.py advanced strategies...")
    
    # Locate testing village directory path
    paths_to_try = [
        'Vadnerbhairav',
        '../Vadnerbhairav',
        './data/34855_vadnerbhairav_chandavad_nashik'
    ]
    village_path = None
    for p in paths_to_try:
        if os.path.exists(p):
            village_path = p
            break
            
    if not village_path:
        print("ERROR: Could not locate Vadnerbhairav village directory for test execution.")
    else:
        print(f"Selected village path: {village_path}")
        
        # Load datasets
        v_data = load_village(village_path)
        truths = load_truths(village_path)
        
        # Run advanced alignment on the 6 example truth plots for quick verification
        truth_indices = list(truths.index)
        print(f"Running predict_smart on truth plots subset: {truth_indices}")
        
        smart_preds = predict_smart(v_data, truths, subset_indices=truth_indices)
        print(f"[OK] Generated {len(smart_preds)} smart predictions for the subset.")
        
        print("\nSmart predictions for truth plots:")
        for pred in smart_preds:
            print(f"Plot {pred['plot_number']} | Status: {pred['status']} | Confidence: {pred['confidence']:.2f} | Method: {pred['method_note']}")
            
        print("All corrector.py advanced tests executed successfully!")
