"""Cross-layer feature extraction shared by training and serving."""

from nrcopilot.features.extractor import (
    MISSING,
    FeatureVector,
    extract_features,
    feature_names,
    features_to_matrix,
)

__all__ = [
    "MISSING",
    "FeatureVector",
    "extract_features",
    "feature_names",
    "features_to_matrix",
]
