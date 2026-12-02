"""Central configuration loader for microscope hardware and stitching defaults.

Loads YAML configuration files from the ``configs/`` directory and provides
accessor functions.  Falls back to sensible built-in defaults when a YAML
file is missing (e.g. first run or running from source without configs).

Usage::

    from py2flamingo.configs.config_loader import get_hardware_config, get_stitching_defaults

    hw = get_hardware_config()
    fov = hw.fov_mm              # Derived: sensor_pixel * sensor_width / system_mag / 1000
    pixel = hw.effective_pixel_size_um  # Derived: sensor_pixel / system_mag

    stitch_cfg = get_stitching_defaults()
    chunks = stitch_cfg["zarr"]["chunks"]
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

_CONFIGS_DIR = Path(__file__).parent


def deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``overlay`` into a copy of ``base`` (overlay wins).

    Nested dicts merge key-by-key; any non-dict value (incl. lists) replaces
    the base value wholesale.

    Lives here, in the config layer, because both per-microscope overlays need
    it: this module's ``microscopes:`` block in microscope_hardware.yaml and
    ``visualization.voxel_storage_factory.resolve_visualization_config``, which
    imports it rather than keeping a second copy. Two implementations of a
    merge rule is how the two overlays would quietly stop agreeing.
    """
    out = dict(base)
    for key, val in (overlay or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = val
    return out


# ---------------------------------------------------------------------------
# Microscope hardware configuration
# ---------------------------------------------------------------------------

# Cached singleton — loaded once per process
_hardware_config: Optional["HardwareConfig"] = None

# Live camera AOI (width, height) in pixels, pushed from the camera service as
# frames arrive (and on explicit image-size queries). Overlaid onto
# HardwareConfig so FOV-derived acquisition sizing tracks a cropped sensor.
# None until the camera reports a size.
_camera_aoi: Optional["tuple[int, int]"] = None

# Live camera binning (horizontal, vertical), set by the camera service when it
# reads or sets it. (1, 1) until the camera says otherwise.
_camera_binning: "tuple[int, int]" = (1, 1)


@dataclass
class HardwareConfig:
    """Parsed microscope hardware configuration with derived values.

    Base parameters are loaded from ``microscope_hardware.yaml``.
    Derived values (``system_magnification``, ``effective_pixel_size_um``,
    ``fov_mm``) are computed at construction time.
    """

    # Camera
    sensor_pixel_size_um: float = 6.5
    sensor_width_px: int = 2048
    sensor_height_px: int = 2048
    # Camera ceiling at the FULL sensor height. See max_frame_rate_hz for why
    # this is a full-frame figure rather than the usable rate.
    max_frame_rate_hz_full_frame: float = 40.0

    # Optics
    objective_magnification: float = 16.0
    tube_lens_focal_length_mm: float = 321.0
    reference_tube_lens_mm: float = 200.0
    numerical_aperture: float = 0.4
    immersion_refractive_index: float = 1.33
    camera_x_inverted: bool = True

    # Provenance of the optics values actually in effect, set by the overlay
    # logic in get_hardware_config(): "calibration" > "scope" > "yaml".
    # The objective and tube lens change per objective/project and are reported
    # by the microscope (ScopeSettings.txt), so the YAML values are only a
    # last-resort fallback for disconnected/offline use.
    optics_source: str = "yaml"

    # --- Per-microscope overlay provenance (see _apply_microscope_overlay) ---
    # The scope's own "Microscope name" from ScopeSettings.txt, or None when no
    # readable file is on disk. Set whether or not a YAML overlay matched,
    # because optics_signature keys off it: guard scope-awareness must not
    # depend on whether a given scope happens to have an overlay entry.
    microscope_name: Optional[str] = None
    # Which entry of the YAML's ``microscopes:`` map was actually applied.
    # None => no name, or a name with no matching entry => base YAML alone.
    # Provenance only; a silent no-match looks identical to a correct base load
    # without it, which is why it is logged and carried here.
    microscope_profile: Optional[str] = None
    # What THIS microscope's overlay says the objective SHOULD be. Purely an
    # assertion used to detect a stale scope-reported value — it never wins over
    # the scope (see _apply_optics_overlays). Kept as a separate key from
    # objective_magnification precisely because they are different jobs: one is
    # a value to use, this one is a claim to check. None => nothing asserted.
    expected_objective_magnification: Optional[float] = None
    # Human-readable description of an expected-vs-reported objective
    # disagreement, or None. Surfaced at connect by application._on_settings_loaded.
    optics_disagreement: Optional[str] = None

    # Measured image-plane pixel size (um/px) from the Pixel Calibrator. When
    # set it overrides the magnification-derived pixel size (it is the most
    # accurate source).
    pixel_size_override_um: Optional[float] = None
    # Live camera AOI (active area of interest) in pixels. The camera can be
    # cropped (e.g. 1024x1024 for the low-mag light sheet) on the Mac C++ side
    # or via our Live AOI control. Pixel size is AOI-independent, but the field
    # of view is AOI x pixel_size, so anything that *sizes an acquisition* by
    # FOV (tiling, scan area, jog steps) must use the active AOI, not the full
    # sensor. None => not yet known; callers fall back to the full sensor.
    #
    # The AOI is kept in SENSOR pixels, whatever the camera's binning: at 2x2
    # the camera reports a 1024 x 1024 image for the full 2048 x 2048 sensor,
    # and the AOI here is still 2048 x 2048. Binning changes how many image
    # pixels cover the field, not the field, so everything that sizes an
    # acquisition (AOI x effective_pixel_size_um) is unaffected by it. Code
    # that reads distances off an IMAGE uses image_pixel_size_um and
    # image_width_px / image_height_px instead.
    aoi_width_px: Optional[int] = None
    aoi_height_px: Optional[int] = None
    # Camera binning (1 = none). The server has it from the 2026-11-13 build.
    binning_x: int = 1
    binning_y: int = 1

    # Channel wavelengths
    channel_wavelengths_nm: Dict[int, float] = field(
        default_factory=lambda: {0: 405.0, 1: 488.0, 2: 561.0, 3: 640.0}
    )

    # Stage limits
    stage_limits: Dict[str, float] = field(
        default_factory=lambda: {
            "x_min_mm": 0.0,
            "x_max_mm": 26.0,
            "y_min_mm": 0.0,
            "y_max_mm": 26.0,
            "z_min_mm": 0.0,
            "z_max_mm": 26.0,
            "r_min_deg": -720.0,
            "r_max_deg": 720.0,
        }
    )

    # --- Derived values (computed at init) ---

    @property
    def system_magnification(self) -> float:
        """Total system magnification (objective * tube lens factor)."""
        return self.objective_magnification * (
            self.tube_lens_focal_length_mm / self.reference_tube_lens_mm
        )

    @property
    def effective_pixel_size_um(self) -> float:
        """Image-plane pixel size in micrometers.

        Prefers the measured calibration override when present; otherwise
        ``sensor_pixel / system_mag``.
        """
        if self.pixel_size_override_um:
            return self.pixel_size_override_um
        return self.sensor_pixel_size_um / self.system_magnification

    @property
    def image_pixel_size_um(self) -> float:
        """Sample-plane size of one pixel of a camera IMAGE, in micrometers.

        ``effective_pixel_size_um`` times the horizontal binning: at 2x2 each
        image pixel covers two sensor pixels. Use this to turn a distance
        measured on an image into micrometers; use ``effective_pixel_size_um``
        with the AOI (sensor pixels) to size a field of view.
        """
        return self.effective_pixel_size_um * max(int(self.binning_x), 1)

    @property
    def active_width_px(self) -> int:
        """Active AOI width in SENSOR pixels: the live AOI when known, else
        the full sensor."""
        return int(self.aoi_width_px) if self.aoi_width_px else self.sensor_width_px

    @property
    def active_height_px(self) -> int:
        """Active AOI height in SENSOR pixels: the live AOI when known, else
        the full sensor."""
        return int(self.aoi_height_px) if self.aoi_height_px else self.sensor_height_px

    @property
    def image_width_px(self) -> int:
        """Width of the image the camera delivers: the AOI over the binning."""
        return max(self.active_width_px // max(int(self.binning_x), 1), 1)

    @property
    def image_height_px(self) -> int:
        """Height of the image the camera delivers: the AOI over the binning."""
        return max(self.active_height_px // max(int(self.binning_y), 1), 1)

    @property
    def max_frame_rate_hz(self) -> float:
        """Camera CAPABILITY ceiling for the current AOI, in frames/second.

        A rolling-shutter sCMOS reads one row at a time, so the ceiling scales
        inversely with the number of rows: cropping 2048 -> 1024 roughly doubles
        it. That is a fact about the sensor.

        **Do not derive an acquisition frame rate from this.** Because
        ``z_velocity = z_step * frame_rate`` with a fixed Z step, the acquisition
        frame rate IS the stage speed — so feeding an AOI-scaled ceiling into a
        workflow makes the stage sweep faster purely because the sensor was
        cropped, and every frame comes out motion-blurred. That is exactly what
        happened between 2026-08-07 and 2026-08-09: cropping to 1024 raised the
        requested rate to 80, doubled the Z sweep, and the resulting blur took
        real time to trace because nothing announced the speed change.

        40 fps at the full sensor is the standing configuration for motion and
        acquisition, and it does not change with AOI. Use this property only to
        answer capability questions ("can the hardware sustain this?"), never to
        choose a rate. See ``CameraPanel._max_frame_rate``.
        """
        base = float(self.max_frame_rate_hz_full_frame or 40.0)
        rows = self.active_height_px
        if rows <= 0 or self.sensor_height_px <= 0:
            return base
        return base * (float(self.sensor_height_px) / float(rows))

    @property
    def fov_mm(self) -> float:
        """Field of view (width) in mm at the *active AOI*.

        ``active_width_px * effective_pixel_size``. Tracks a cropped sensor so
        acquisition sizing (tiling, scan area, jog steps) stays correct; use
        :attr:`fov_full_sensor_mm` for acquisitions that always use the whole
        frame (e.g. the LED overview).
        """
        return self.active_width_px * self.effective_pixel_size_um / 1000.0

    @property
    def fov_height_mm(self) -> float:
        """Field of view (height) in mm at the active AOI."""
        return self.active_height_px * self.effective_pixel_size_um / 1000.0

    @property
    def fov_um(self) -> float:
        """Field of view (width) in micrometers at the active AOI."""
        return self.fov_mm * 1000.0

    @property
    def fov_full_sensor_mm(self) -> float:
        """Field of view (width) in mm across the full sensor, ignoring crop."""
        return self.sensor_width_px * self.effective_pixel_size_um / 1000.0

    @property
    def optics_signature(self) -> str:
        """Stable descriptor of the optics that determine pixel size.

        Built from the microscope name, the magnification path (objective x
        tube/ref) and the sensor pixel size — deliberately NOT from
        ``pixel_size_override_um``, so it describes the *hardware* configuration
        independent of any measured calibration. Used to detect
        objective/tube/camera changes and to decide whether a saved pixel
        calibration still applies.

        The NAME is in here because ``pixel_calibration.json`` and
        ``optics_guard.json`` are single global files shared by every scope.
        Without it, two microscopes that happen to report the same magnification
        produce an identical signature, so a calibration measured on one would be
        applied verbatim on the other with the guard reporting no problem. An
        unnamed scope keeps the old two-part form so an existing acknowledgement
        for a single-scope setup is not invalidated for no reason.
        """
        optics = f"{self.system_magnification:.3f}|{self.sensor_pixel_size_um:.3f}"
        if not self.microscope_name:
            return optics
        return f"{self.microscope_name.strip().lower()}|{optics}"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HardwareConfig":
        """Create from a nested YAML dict."""
        camera = data.get("camera", {})
        optics = data.get("optics", {})
        limits = data.get("stage_limits", {})
        wavelengths_raw = data.get("channel_wavelengths_nm", {})

        # Parse channel wavelengths (YAML may use string or int keys)
        wavelengths = {}
        for k, v in wavelengths_raw.items():
            wavelengths[int(k)] = float(v)

        return cls(
            sensor_pixel_size_um=camera.get("sensor_pixel_size_um", 6.5),
            sensor_width_px=camera.get("sensor_width_px", 2048),
            sensor_height_px=camera.get("sensor_height_px", 2048),
            max_frame_rate_hz_full_frame=camera.get(
                "max_frame_rate_hz_full_frame", 40.0
            ),
            objective_magnification=optics.get("objective_magnification", 16.0),
            tube_lens_focal_length_mm=optics.get("tube_lens_focal_length_mm", 321.0),
            reference_tube_lens_mm=optics.get("reference_tube_lens_mm", 200.0),
            numerical_aperture=optics.get("numerical_aperture", 0.4),
            immersion_refractive_index=optics.get("immersion_refractive_index", 1.33),
            camera_x_inverted=optics.get("camera_x_inverted", True),
            expected_objective_magnification=(
                float(optics["expected_objective_magnification"])
                if optics.get("expected_objective_magnification") is not None
                else None
            ),
            channel_wavelengths_nm=wavelengths
            or {
                0: 405.0,
                1: 488.0,
                2: 561.0,
                3: 640.0,
            },
            stage_limits=limits
            or {
                "x_min_mm": 0.0,
                "x_max_mm": 26.0,
                "y_min_mm": 0.0,
                "y_max_mm": 26.0,
                "z_min_mm": 0.0,
                "z_max_mm": 26.0,
                "r_min_deg": -720.0,
                "r_max_deg": 720.0,
            },
        )


# Runtime sources for the optics that override the static YAML. Paths are
# CWD-relative to match the rest of the app (connection_service writes
# ScopeSettings.txt to ``microscope_settings/`` relative to the working dir).
def _scope_settings_path() -> Path:
    # CWD-relative, matching where connection_service writes the file. NOTE:
    # ConfigurationService instead walks UP from the CWD to find the project
    # root, so launched from a subdirectory the two can read different
    # ScopeSettings.txt files — hardware config keyed off one scope, stage
    # limits off another. Not closed here: a module-level base-path override
    # is sticky global state that leaks between the app, the headless path and
    # tests, which is a worse failure than the narrow one it fixes. The launcher
    # cds to the project root, so the two agree in practice.
    return Path("microscope_settings") / "ScopeSettings.txt"


def _pixel_calibration_path() -> Path:
    return scoped_settings_read_path("pixel_calibration.json")


def _settings_value(path: Path, key: str) -> Optional[str]:
    """The first ``key`` in a settings file, in any section, or None
    (the one settings parser, ``file_handlers.text_to_dict``)."""
    from py2flamingo.utils.file_handlers import text_to_dict
    from py2flamingo.utils.workflow_keys import find_value

    return find_value(text_to_dict(path), key)


def _settings_number(path: Path, key: str) -> Optional[float]:
    value = _settings_value(path, key)
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _read_scope_optics(path: Optional[Path] = None) -> Optional[Dict[str, float]]:
    """Read the microscope-reported optics from ScopeSettings.txt.

    ScopeSettings.txt is downloaded from the scope on connect and folds the
    system magnification into ``Objective lens magnification`` with the tube
    lens expressed against a 200 mm reference (matching the pixel-size formula
    in ``connection_service.get_microscope_settings``). Returns
    ``{objective_magnification, tube_lens_focal_length_mm,
    reference_tube_lens_mm}`` or None when the file/fields are absent.
    """
    path = path or _scope_settings_path()
    try:
        if not path.exists():
            return None
        mag = _settings_number(path, "Objective lens magnification")
        if mag is None:
            return None
        tube = _settings_number(path, "Tube lens design focal length (mm)")
        return {
            "objective_magnification": mag,
            # Scope expresses the tube lens against a 200 mm reference.
            "tube_lens_focal_length_mm": tube if tube is not None else 200.0,
            "reference_tube_lens_mm": 200.0,
        }
    except Exception:
        logger.debug("Could not read scope optics from %s", path, exc_info=True)
        return None


def optics_signature_matches(stored: Optional[str], current: Optional[str]) -> bool:
    """Does a stored optics signature describe the same optics as ``current``?

    Tolerates the LEGACY two-part form. Signatures used to be
    ``"{mag}|{sensor_px}"``; they are now ``"{name}|{mag}|{sensor_px}"`` so that
    two scopes reporting the same magnification cannot share one entry in the
    single global ``pixel_calibration.json`` / ``optics_guard.json``.

    Without this, adding the name would have re-signed every existing install's
    optics with NO hardware change: the stored acknowledgement would stop
    matching, blocking acquisition with "the optics changed (6.205|6.500 ->
    n7|6.205|6.500)" — identical numbers — and a calibration stamped in the old
    form would be silently discarded, changing the effective pixel size. A
    legacy signature predates multi-scope support, so it can only have come from
    the one scope then in use; treating it as matching whatever scope reports
    those same optics today is both safe and what the user meant.

    Settling on a state rewrites the signature in the new form, so legacy
    entries age out on their own.
    """
    if not stored or not current:
        return False
    if stored == current:
        return True
    # Legacy "mag|sensor" against today's "name|mag|sensor".
    return stored.count("|") == 1 and current.endswith("|" + stored)


def _read_scope_microscope_name(path: Optional[Path] = None) -> Optional[str]:
    """The scope's own ``Microscope name`` from ScopeSettings.txt, or None.

    Reads the SAME file :func:`_read_scope_optics` already opens, which is what
    makes this safe to call at import time: the file is written on every connect
    and persists on disk between runs, so the name is available before any
    connection is made. Deliberately does NOT route through
    ``ConfigurationService`` — that caches its parse at construction, and this
    module must also work offline with no service layer at all (the headless
    and stitcher paths).

    Returns None for a missing file or a blank value, so a truncated file can
    never key an overlay.
    """
    path = path or _scope_settings_path()
    try:
        if not path.exists():
            return None
        return (_settings_value(path, "Microscope name") or "").strip() or None
    except Exception:
        logger.debug("Could not read microscope name from %s", path, exc_info=True)
        return None


def _apply_microscope_overlay(
    data: Dict[str, Any], scope_name: Optional[str]
) -> "tuple[Dict[str, Any], Optional[str]]":
    """Deep-merge ``data['microscopes'][scope_name]`` over the base YAML.

    Mirrors ``resolve_visualization_config`` so the hardware and visualization
    overlays behave identically: case-insensitive name match, and the
    ``microscopes`` key is stripped UNCONDITIONALLY (match or not) so
    :meth:`HardwareConfig.from_dict` can never see it.

    Returns ``(merged_data, matched_key_or_None)``.
    """
    micros = (data.get("microscopes") or {}) if isinstance(data, dict) else {}
    matched: Optional[str] = None
    if scope_name and micros:
        matched = next(
            (k for k in micros if str(k).strip().lower() == scope_name.strip().lower()),
            None,
        )
        if matched is not None:
            logger.info(
                "Applying per-microscope hardware overlay '%s' for scope '%s'",
                matched,
                scope_name,
            )
            data = deep_merge(data, micros.get(matched) or {})
        else:
            # Not silent: a typo'd key looks exactly like a correct base load.
            logger.info(
                "No per-microscope hardware overlay for scope '%s' "
                "(available: %s); using base config",
                scope_name,
                ", ".join(sorted(str(k) for k in micros)) or "none",
            )
    data = dict(data)
    data.pop("microscopes", None)
    return data, matched


def scoped_settings_read_path(filename: str) -> Path:
    """Where to READ a per-microscope settings file from.

    Prefers ``microscope_settings/{name}_{filename}``, falling back to the
    shared pre-split ``microscope_settings/{filename}`` when this scope has no
    copy of its own yet.

    Deliberately NOT a migration. These files (``pixel_calibration.json``,
    ``optics_guard.json``) carry an ``optics_signature`` that already says which
    optics they describe, and that signature now includes the microscope name —
    so the existing gates reject a foreign scope's file on their own. Copying
    them around would mean guessing an owner the file never recorded. The shared
    file simply keeps working as a fallback until this scope writes its own,
    which happens the first time anyone calibrates on it.
    """
    settings = Path("microscope_settings")
    name = _read_scope_microscope_name()
    if name:
        scoped = settings / f"{name}_{filename}"
        if scoped.exists():
            return scoped
    return settings / filename


def scoped_settings_write_path(filename: str) -> Path:
    """Where to WRITE a per-microscope settings file.

    Always this scope's own copy when a name is known, so measuring on one
    instrument can never overwrite another's. Falls back to the shared name only
    when there is no scope name to attribute the file to (offline / headless).
    """
    settings = Path("microscope_settings")
    settings.mkdir(exist_ok=True)
    name = _read_scope_microscope_name()
    return settings / (f"{name}_{filename}" if name else filename)


def _read_calibration(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Read pixel_calibration.json -> the ``calibration`` dict, or None.

    Returns the dict containing at least ``mean_pixel_size_um`` and (for newer
    files) ``optics_signature``.
    """
    import json

    path = path or _pixel_calibration_path()
    try:
        if not path.exists():
            return None
        return (json.loads(path.read_text()) or {}).get("calibration") or None
    except Exception:
        logger.debug("Could not read calibration from %s", path, exc_info=True)
        return None


def get_hardware_config(force_reload: bool = False) -> HardwareConfig:
    """Load (or return cached) microscope hardware configuration.

    The static ``configs/microscope_hardware.yaml`` supplies fixed hardware
    (sensor, NA, stage limits) and *fallback* optics. The objective and tube
    lens change per objective/project and are reported by the microscope, so
    they are overlaid, highest priority first:

      1. ``microscope_settings/pixel_calibration.json`` — measured pixel size.
      2. ``microscope_settings/ScopeSettings.txt`` — scope-reported optics
         (refreshed on every connect).
      3. the YAML values — last resort for disconnected/offline use.

    Args:
        force_reload: If True, re-read the YAML and overlays even if cached.

    Returns:
        HardwareConfig with base, overlaid, and derived values.
    """
    global _hardware_config
    if _hardware_config is not None and not force_reload:
        return _hardware_config

    yaml_path = _CONFIGS_DIR / "microscope_hardware.yaml"
    scope_name = _read_scope_microscope_name()
    if yaml_path.exists():
        try:
            with open(yaml_path, "r") as f:
                data = yaml.safe_load(f)
            data, matched = _apply_microscope_overlay(data or {}, scope_name)
            cfg = HardwareConfig.from_dict(data)
            cfg.microscope_profile = matched
        except Exception:
            logger.exception("Error loading %s, using defaults", yaml_path)
            cfg = HardwareConfig()
    else:
        logger.warning(
            "microscope_hardware.yaml not found at %s, using built-in defaults",
            yaml_path,
        )
        cfg = HardwareConfig()
    # Set regardless of which branch ran, and regardless of whether an overlay
    # matched: optics_signature keys off this.
    cfg.microscope_name = scope_name

    _apply_optics_overlays(cfg)
    _hardware_config = cfg
    logger.info(
        "Hardware config ready (scope=%s, profile=%s, optics_source=%s, "
        "system_mag=%.2fx, pixel=%.4fum, FOV=%.4fmm)",
        cfg.microscope_name or "unknown",
        cfg.microscope_profile or "base",
        cfg.optics_source,
        cfg.system_magnification,
        cfg.effective_pixel_size_um,
        cfg.fov_mm,
    )
    return _hardware_config


def _apply_optics_overlays(cfg: HardwareConfig) -> None:
    """Overlay scope-reported optics and measured pixel size onto ``cfg``.

    Mutates ``cfg`` in place, setting ``optics_source`` to the winning source.
    """
    scope = _read_scope_optics()
    if scope:
        cfg.objective_magnification = scope["objective_magnification"]
        cfg.tube_lens_focal_length_mm = scope["tube_lens_focal_length_mm"]
        cfg.reference_tube_lens_mm = scope["reference_tube_lens_mm"]
        cfg.optics_source = "scope"

        # The scope stays authoritative — but when this microscope's overlay
        # asserts a different objective, say so. A stale server objective is not
        # a cosmetic disagreement: pixel size, field of view, tile spacing and
        # FOV-derived jog steps all scale with it, so a 1.5x error steps the
        # stage 1.5x further than the UI says. Liara shipped a stale 17 against
        # a measured 25.48 and it took a full wrong stitch to notice.
        expected = cfg.expected_objective_magnification
        reported = float(scope["objective_magnification"])
        if expected and expected > 0 and reported > 0:
            delta = abs(reported - expected) / expected
            if delta > 0.02:
                cfg.optics_disagreement = (
                    f"{cfg.microscope_name or 'This microscope'} is configured to "
                    f"expect a {expected:.2f}x objective, but the scope reports "
                    f"{reported:.3f}x ({delta * 100:.0f}% off).\n\n"
                    f"The scope value WINS, so pixel size, field of view, tile "
                    f"spacing and FOV-derived jog steps are all currently derived "
                    f"from {reported:.3f}x "
                    f"({cfg.sensor_pixel_size_um / reported:.4f} um/px) rather than "
                    f"{expected:.2f}x "
                    f"({cfg.sensor_pixel_size_um / expected:.4f} um/px).\n\n"
                    f"If the scope is the stale one, run the Pixel Calibrator and "
                    f"push the measured magnification to the scope."
                )
                logger.warning("Optics disagreement: %s", cfg.optics_disagreement)

    # A measured calibration is the most accurate pixel size, BUT only if it
    # was taken at the current optics. Applying a stale calibration (e.g. from a
    # previous objective) would silently override the correct scope value — so
    # gate it on the optics signature. Calibrations written before signatures
    # existed (no signature stored) are applied for backward compatibility.
    cal = _read_calibration()
    if cal and cal.get("mean_pixel_size_um"):
        cal_sig = cal.get("optics_signature")
        cur_sig = cfg.optics_signature
        if cal_sig is None or optics_signature_matches(cal_sig, cur_sig):
            cfg.pixel_size_override_um = float(cal["mean_pixel_size_um"])
            cfg.optics_source = "calibration"
        else:
            # Say what the calibration MEASURED, not just the label it carries.
            # The signature records what the config *believed* the optics were
            # at capture time, which can be a nominal value the calibration
            # itself then disproved: the 2026-06-26 calibration was stamped
            # "5.000" (the YAML fallback of the day) while measuring 1.0276
            # um/px, i.e. ~6.33x. Comparing labels alone made a 1.9% real
            # disagreement look like a 19% one, and read as an objective swap.
            implied = ""
            try:
                measured = float(cal["mean_pixel_size_um"])
                if measured > 0:
                    implied = (
                        f" It measured {measured:.4f} µm/px, implying "
                        f"{cfg.sensor_pixel_size_um / measured:.3f}x — compare "
                        f"that against the scope, not against the label."
                    )
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                pass
            logger.warning(
                "Ignoring pixel calibration: recorded at optics %s (what the "
                "config believed when it was taken) but the scope now reports "
                "%s.%s Re-measure or accept the scope value.",
                cal_sig,
                cur_sig,
                implied,
            )

    # Overlay the live camera AOI (crop) so the field of view tracks it. Pixel
    # size is AOI-independent, so this is deliberately separate from the optics
    # overlays above and never affects the optics signature.
    if _camera_aoi:
        cfg.aoi_width_px, cfg.aoi_height_px = _camera_aoi
    cfg.binning_x, cfg.binning_y = _camera_binning


def invalidate_hardware_config() -> None:
    """Drop the cached HardwareConfig so the next call re-reads all sources.

    Call after the scope's ScopeSettings.txt is refreshed (on connect) or a
    new pixel calibration is saved, so the overlaid optics take effect.
    """
    global _hardware_config
    _hardware_config = None


def set_camera_aoi(width: int, height: int) -> None:
    """Record the live camera AOI (SENSOR pixels) and refresh FOV-derived values.

    Called by the camera service whenever it learns the active image size
    (first live frame, or an explicit IMAGE_SIZE_GET) — this captures AOI
    changes made on the Mac C++ side as well as via our Live AOI control.
    Invalidates the cached :class:`HardwareConfig` so the next
    :func:`get_hardware_config` reflects the new field of view. No-op when the
    size is unchanged or non-positive.
    """
    global _camera_aoi
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return
    if w <= 0 or h <= 0:
        return
    if _camera_aoi == (w, h):
        return
    _camera_aoi = (w, h)
    logger.info("Camera AOI set to %dx%d px; field of view will track the crop", w, h)
    invalidate_hardware_config()


def get_camera_aoi() -> Optional["tuple[int, int]"]:
    """Return the last-known live camera AOI (width, height) in SENSOR px, or None."""
    return _camera_aoi


def set_camera_binning(horizontal: int, vertical: int) -> None:
    """Record the camera's binning and refresh the values derived from it.

    Called by the camera service whenever it reads or sets the binning. No-op
    when unchanged or not positive.
    """
    global _camera_binning
    try:
        h, v = int(horizontal), int(vertical)
    except (TypeError, ValueError):
        return
    if h <= 0 or v <= 0 or _camera_binning == (h, v):
        return
    _camera_binning = (h, v)
    logger.info("Camera binning is %dx%d", h, v)
    invalidate_hardware_config()


# ---------------------------------------------------------------------------
# Stitching defaults
# ---------------------------------------------------------------------------

_stitching_defaults: Optional[Dict[str, Any]] = None


def get_stitching_defaults(force_reload: bool = False) -> Dict[str, Any]:
    """Load (or return cached) stitching pipeline default configuration.

    Reads ``configs/stitching_config.yaml`` and returns the raw dict.
    Falls back to an empty dict if the file is missing (callers should
    use ``.get(key, fallback)`` for any value they read).

    Args:
        force_reload: If True, re-read the YAML file.

    Returns:
        Dict of stitching defaults (nested structure matching the YAML).
    """
    global _stitching_defaults
    if _stitching_defaults is not None and not force_reload:
        return _stitching_defaults

    yaml_path = _CONFIGS_DIR / "stitching_config.yaml"
    if yaml_path.exists():
        try:
            with open(yaml_path, "r") as f:
                _stitching_defaults = yaml.safe_load(f) or {}
            logger.info("Loaded stitching defaults from %s", yaml_path)
        except Exception:
            logger.exception("Error loading %s, using empty defaults", yaml_path)
            _stitching_defaults = {}
    else:
        logger.warning(
            "stitching_config.yaml not found at %s, using built-in defaults",
            yaml_path,
        )
        _stitching_defaults = {}

    return _stitching_defaults


# ---------------------------------------------------------------------------
# Helper: apply stitching YAML defaults to a StitchingConfig
# ---------------------------------------------------------------------------
