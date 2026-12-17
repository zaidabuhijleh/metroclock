from . import (
    alpine_cabin,
    aurora_waves,
    beach,
    cellular_reef,
    contour_drift,
    coral_mist,
    ember_bloom,
    endless_current,
    ink_advection,
    interference_bloom,
    lace_diffusion,
    lava_lamp,
    liquid_chroma,
    lofi_cat,
    oil_slick,
    ripple_tiles,
    ridge_silk,
    sea_glass,
    sunset_trail,
    superformula_bloom,
    thermal_flow,
    turing_morph,
)

SCENES = [
    beach,
    sunset_trail,
    alpine_cabin,
    lofi_cat,
    thermal_flow,
    liquid_chroma,
    endless_current,
    ink_advection,
    coral_mist,
    oil_slick,
    lava_lamp,
    aurora_waves,
    contour_drift,
    ripple_tiles,
    sea_glass,
    ember_bloom,
    cellular_reef,
    interference_bloom,
    lace_diffusion,
    turing_morph,
    superformula_bloom,
    ridge_silk,
]

SCENE_KEYS = tuple(scene.__name__.split(".")[-1] for scene in SCENES)

COLLECTIONS = {
    collection: tuple(scene for scene in SCENES if scene.COLLECTION == collection)
    for collection in ("Places", "Cozy", "Flow", "Patterns")
}
