"""
Geospatial and image processing utility functions for boundary correction alignment.
"""

import os
from pathlib import Path
import numpy as np
import geopandas as gpd
import rasterio
from rasterio.windows import from_bounds
from rasterio.features import rasterize
from shapely.geometry import Polygon, MultiPolygon
from shapely.affinity import translate
from shapely.ops import transform as shp_transform
from pyproj import Transformer
from skimage.color import rgb2gray
from skimage.feature import canny
from skimage.registration import phase_cross_correlation
from scipy.ndimage import distance_transform_edt

# Global cache to reuse pyproj Transformer instances (extremely critical for execution speed)
_transformer_cache = {}

def get_transformer(from_crs, to_crs):
    """Retrieves or instantiates a cached pyproj Transformer for coordinate transformation."""
    key = (str(from_crs), str(to_crs))
    if key not in _transformer_cache:
        _transformer_cache[key] = Transformer.from_crs(from_crs, to_crs, always_xy=True)
    return _transformer_cache[key]

def load_village(village_path):
    """Loads input.geojson, imagery.tif, and optionally boundaries.tif.
    
    Args:
        village_path (str | Path): Path to the village directory.
        
    Returns:
        dict: A dictionary with keys: 'plots', 'imagery', 'boundaries', 'imagery_path', 'boundaries_path'
    """
    vp = Path(village_path)
    plots_path = vp / 'input.geojson'
    imagery_path = vp / 'imagery.tif'
    boundaries_path = vp / 'boundaries.tif'

    if not plots_path.exists():
        raise FileNotFoundError(f"input.geojson not found in {village_path}")
    if not imagery_path.exists():
        raise FileNotFoundError(f"imagery.tif not found in {village_path}")

    # Load plots GeoJSON
    plots = gpd.read_file(plots_path)
    plots['plot_number'] = plots['plot_number'].astype(str)
    plots = plots.set_index('plot_number', drop=False)

    # Open imagery using rasterio
    imagery = rasterio.open(imagery_path)
    
    # Open boundaries.tif if it exists
    boundaries = None
    if boundaries_path.exists():
        boundaries = rasterio.open(boundaries_path)
    else:
        boundaries_path = None

    return {
        'plots': plots,
        'imagery': imagery,
        'boundaries': boundaries,
        'imagery_path': imagery_path,
        'boundaries_path': boundaries_path
    }

def load_truths(village_path):
    """Loads example_truths.geojson from the village path.
    
    Args:
        village_path (str | Path): Path to the village directory.
        
    Returns:
        gpd.GeoDataFrame: A GeoDataFrame indexed by plot_number.
    """
    truths_path = Path(village_path) / 'example_truths.geojson'
    if not truths_path.exists():
        raise FileNotFoundError(f"example_truths.geojson not found in {village_path}")
    
    truths = gpd.read_file(truths_path)
    truths['plot_number'] = truths['plot_number'].astype(str)
    truths = truths.set_index('plot_number', drop=False)
    return truths

def get_plot_patch(plot_geometry, imagery_dataset, buffer_factor=2.0):
    """Crops the imagery dataset to the area surrounding the plot geometry plus a buffer.
    
    Args:
        plot_geometry (shapely.geometry.base.BaseGeometry): Plot geometry in EPSG:4326.
        imagery_dataset (rasterio.DatasetReader): Opened imagery dataset.
        buffer_factor (float): Factor to expand bounds by. e.g., 2.0 doubles the width/height.
        
    Returns:
        tuple: (image_patch (H, W, C), transform, window)
    """
    # Project the plot geometry to the imagery's coordinate reference system (typically EPSG:3857)
    transformer = get_transformer('EPSG:4326', imagery_dataset.crs)
    projected_geom = shp_transform(transformer.transform, plot_geometry)
    
    # Calculate bounds and expand them using the buffer factor
    minx, miny, maxx, maxy = projected_geom.bounds
    w = maxx - minx
    h = maxy - miny
    dx = min(w * (buffer_factor - 1.0) / 2.0, 30.0)
    dy = min(h * (buffer_factor - 1.0) / 2.0, 30.0)
    
    left = minx - dx
    bottom = miny - dy
    right = maxx + dx
    top = maxy + dy
    
    # Clip bounds to the dataset extent to avoid negative indexing or invalid reads
    dl, db, dr, dt = imagery_dataset.bounds
    left = max(left, dl)
    bottom = max(bottom, db)
    right = min(right, dr)
    top = min(top, dt)
    
    if right <= left or top <= bottom:
        raise ValueError("Buffered plot coordinates lie entirely outside imagery bounds.")
        
    # Read the data for the window
    window = from_bounds(left, bottom, right, top, transform=imagery_dataset.transform)
    num_bands = min(imagery_dataset.count, 3)  # Read up to 3 bands (RGB)
    rgb = imagery_dataset.read(list(range(1, num_bands + 1)), window=window)
    
    # Transpose from (C, H, W) to (H, W, C) for standard image processing
    if len(rgb.shape) == 3:
        image_patch = np.transpose(rgb, (1, 2, 0))
    else:
        image_patch = np.expand_dims(rgb, axis=-1)
        
    win_transform = imagery_dataset.window_transform(window)
    return image_patch, win_transform, window

def geometry_to_pixels(geometry, transform):
    """Converts shapely geometry coordinates to pixel coordinates.
    
    Args:
        geometry (shapely.geometry.base.BaseGeometry): Geometry in the same CRS as the transform.
        transform (affine.Affine): Affine transform mapping pixel (col, row) to map (x, y).
        
    Returns:
        np.ndarray: An array of shape (N, 2) containing pixel [row, col] pairs.
    """
    inv_trans = ~transform
    
    def coords_to_pixels(coords):
        pixels = []
        for x, y in coords:
            col, row = inv_trans * (x, y)
            pixels.append([row, col])
        return np.array(pixels)

    if isinstance(geometry, Polygon):
        return coords_to_pixels(geometry.exterior.coords)
    elif isinstance(geometry, MultiPolygon):
        all_pixels = []
        for poly in geometry.geoms:
            all_pixels.append(coords_to_pixels(poly.exterior.coords))
        return np.vstack(all_pixels) if all_pixels else np.empty((0, 2))
    else:
        coords = list(geometry.coords) if hasattr(geometry, 'coords') else []
        if not coords and hasattr(geometry, 'centroid'):
            coords = [(geometry.centroid.x, geometry.centroid.y)]
        return coords_to_pixels(coords)

def pixels_to_geometry(pixel_coords, transform, transformer=None):
    """Converts pixel coordinates back to a shapely Polygon.
    
    Args:
        pixel_coords (list | np.ndarray): Pixel coordinate pairs as [row, col].
        transform (affine.Affine): Affine transform mapping pixel (col, row) to map (x, y).
        transformer (pyproj.Transformer): Optional transformer from projected CRS to EPSG:4326.
        
    Returns:
        shapely.geometry.Polygon: Polygon representing the coordinates.
    """
    coords = []
    for row, col in pixel_coords:
        x, y = transform * (col, row)
        if transformer is not None:
            lon, lat = transformer.transform(x, y)
            coords.append((lon, lat))
        else:
            coords.append((x, y))
    return Polygon(coords)

def translate_geometry(geometry, dx, dy):
    """Shifts a geometry by dx degrees longitude/meters, dy degrees latitude/meters.
    
    Args:
        geometry (shapely.geometry.base.BaseGeometry): Input geometry.
        dx (float): Shift offset along x axis (longitude/easting).
        dy (float): Shift offset along y axis (latitude/northing).
        
    Returns:
        shapely.geometry.base.BaseGeometry: The translated geometry.
    """
    return translate(geometry, xoff=dx, yoff=dy)

def compute_iou(geom1, geom2):
    """Computes Intersection over Union (IoU) between two shapely geometries.
    
    Args:
        geom1 (shapely.geometry.base.BaseGeometry): First geometry.
        geom2 (shapely.geometry.base.BaseGeometry): Second geometry.
        
    Returns:
        float: IoU score between 0.0 and 1.0.
    """
    if geom1 is None or geom2 is None or geom1.is_empty or geom2.is_empty:
        return 0.0
    if not geom1.is_valid:
        geom1 = geom1.buffer(0)
    if not geom2.is_valid:
        geom2 = geom2.buffer(0)
    union_area = geom1.union(geom2).area
    if union_area == 0:
        return 0.0
    return float(geom1.intersection(geom2).area / union_area)

def detect_edges(image_patch):
    """Converts patch to grayscale if needed and applies Canny edge detection.
    
    Args:
        image_patch (np.ndarray): Image array of shape (H, W, C).
        
    Returns:
        np.ndarray: Edge binary map with values 0 or 255.
    """
    if len(image_patch.shape) == 3 and image_patch.shape[2] >= 3:
        gray = rgb2gray(image_patch[:, :, :3])
    else:
        gray = np.squeeze(image_patch)
        
    # Standard Canny edge detector
    edges = canny(gray, sigma=1.5)
    return (edges.astype(np.uint8) * 255)

def compute_shift_from_edges(plot_geometry, image_patch, transform, imagery_crs='EPSG:3857'):
    """Uses phase correlation to find the best shift translation.
    
    Args:
        plot_geometry (shapely.geometry.base.BaseGeometry): Plot geometry in EPSG:4326.
        image_patch (np.ndarray): Image array crop.
        transform (affine.Affine): Affine transform of the patch.
        imagery_crs (str): CRS of the imagery dataset.
        
    Returns:
        tuple: (dx, dy) shift offset in geographic degrees (EPSG:4326).
    """
    # 1. Detect edges on image patch
    image_edges = detect_edges(image_patch)

    # 2. Project the plot geometry to the imagery CRS
    to_proj = get_transformer('EPSG:4326', imagery_crs)
    to_wgs84 = get_transformer(imagery_crs, 'EPSG:4326')
    projected_geom = shp_transform(to_proj.transform, plot_geometry)

    # 3. Rasterize boundary of the projected geometry on the patch grid
    boundary = projected_geom.boundary
    plot_edges = rasterize(
        [(boundary, 255)],
        out_shape=image_patch.shape[:2],
        transform=transform,
        fill=0
    )

    # 4. Use Phase Correlation to find pixel shift
    # shift returns as [row_shift, col_shift]
    shift, error, diffphase = phase_cross_correlation(
        image_edges,
        plot_edges,
        upsample_factor=10
    )
    row_shift, col_shift = shift[0], shift[1]

    # 5. Map pixel shift back to projected coordinate shift (meters)
    x0, y0 = transform * (0, 0)
    x1, y1 = transform * (col_shift, row_shift)
    dx_m = x1 - x0
    dy_m = y1 - y0

    # 6. Convert projected offset to degrees of WGS84
    c_x, c_y = projected_geom.centroid.x, projected_geom.centroid.y
    lon0, lat0 = to_wgs84.transform(c_x, c_y)
    lon1, lat1 = to_wgs84.transform(c_x + dx_m, c_y + dy_m)
    
    dx = lon1 - lon0
    dy = lat1 - lat0
    
    return dx, dy

def edge_alignment_score(plot_geometry, edge_map, transform, imagery_crs='EPSG:3857', sigma=2.0, dist_map=None):
    """Scores how well a polygon boundary aligns with detected edges using Chamfer distance.
    
    Args:
        plot_geometry (shapely.geometry.base.BaseGeometry): Plot geometry in EPSG:4326 or projected CRS.
        edge_map (np.ndarray): Binary edge map (0 and non-zero).
        transform (affine.Affine): Affine transform of the patch.
        imagery_crs (str): CRS of the imagery dataset.
        sigma (float): Tolerance threshold for alignment score decay.
        dist_map (np.ndarray): Precomputed distance transform map of the edge_map.
        
    Returns:
        float: Alignment score between 0.0 (no alignment) and 1.0 (perfect alignment).
    """
    # 1. Project the plot geometry to the imagery CRS if not already projected
    minx, miny, maxx, maxy = plot_geometry.bounds
    if maxx > 180.0 or minx < -180.0:
        projected_geom = plot_geometry
    else:
        to_proj = get_transformer('EPSG:4326', imagery_crs)
        projected_geom = shp_transform(to_proj.transform, plot_geometry)

    # 2. Rasterize the boundary
    boundary = projected_geom.boundary
    plot_edges = rasterize(
        [(boundary, 1)],
        out_shape=edge_map.shape[:2] if dist_map is None else dist_map.shape[:2],
        transform=transform,
        fill=0
    )

    if np.sum(plot_edges) == 0:
        return 0.0

    # 3. Compute distance transform of the binary edge map (on background) if not provided
    if dist_map is None:
        binary_edges = (edge_map > 0)
        if not np.any(binary_edges):
            return 0.0
        dist_map = distance_transform_edt(~binary_edges)

    # 4. Compute alignment score based on boundary pixel distances
    boundary_dists = dist_map[plot_edges > 0]
    score = float(np.mean(np.exp(-boundary_dists / sigma)))
    return score

if __name__ == '__main__':
    print("Testing utils.py helper functions...")
    
    # Find testing village directory path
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
        
        # Test 1 & 2: Loading functions
        v_data = load_village(village_path)
        print(f"[OK] load_village loaded {len(v_data['plots'])} plots.")
        
        truths = load_truths(village_path)
        print(f"[OK] load_truths loaded {len(truths)} example truths.")
        
        # Test 3: Crop plot patch
        test_pn = truths.index[0]
        test_geom = v_data['plots'].loc[test_pn, 'geometry']
        patch, win_trans, win = get_plot_patch(test_geom, v_data['imagery'], buffer_factor=2.0)
        print(f"[OK] get_plot_patch shape: {patch.shape}")
        
        # Test 4: geometry_to_pixels
        to_proj = get_transformer('EPSG:4326', v_data['imagery'].crs)
        proj_geom = shp_transform(to_proj.transform, test_geom)
        pixels = geometry_to_pixels(proj_geom, win_trans)
        print(f"[OK] geometry_to_pixels shape: {pixels.shape}, range: min_row={pixels[:,0].min():.1f}, max_row={pixels[:,0].max():.1f}")
        
        # Test 5: pixels_to_geometry
        to_wgs84 = get_transformer(v_data['imagery'].crs, 'EPSG:4326')
        reconstructed_geom = pixels_to_geometry(pixels, win_trans, transformer=to_wgs84)
        print(f"[OK] pixels_to_geometry created polygon of area: {reconstructed_geom.area:.10f}")
        
        # Test 6 & 7: translate_geometry and compute_iou
        translated = translate_geometry(test_geom, 0.0001, 0.0001)
        iou_shifted = compute_iou(test_geom, translated)
        iou_self = compute_iou(test_geom, test_geom)
        print(f"[OK] translate_geometry and compute_iou: self_IoU={iou_self:.3f}, shifted_IoU={iou_shifted:.3f}")
        
        # Test 8: detect_edges
        edge_map = detect_edges(patch)
        print(f"[OK] detect_edges shape: {edge_map.shape}, edges count: {np.count_nonzero(edge_map)}")
        
        # Test 9: compute_shift_from_edges
        dx, dy = compute_shift_from_edges(test_geom, patch, win_trans, imagery_crs=v_data['imagery'].crs)
        print(f"[OK] compute_shift_from_edges: dx={dx:.7f}, dy={dy:.7f}")
        
        # Test 10: edge_alignment_score
        score_before = edge_alignment_score(test_geom, edge_map, win_trans, imagery_crs=v_data['imagery'].crs)
        corrected_geom = translate_geometry(test_geom, dx, dy)
        score_after = edge_alignment_score(corrected_geom, edge_map, win_trans, imagery_crs=v_data['imagery'].crs)
        print(f"[OK] edge_alignment_score: before={score_before:.3f}, after={score_after:.3f}")
        
        print("All utils.py test items executed successfully!")
