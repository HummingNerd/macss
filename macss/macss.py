import ctypes
import time
import numpy as np
import os
import warnings


class RegionError(ValueError):
    """Raised when a region is invalid or out of screen bounds."""
    pass


class macss:
    def __init__(self):
        current_dir = os.path.dirname(os.path.abspath(__file__))
        lib_path = os.path.join(current_dir, 'libScreenCapture.dylib')

        if not os.path.exists(lib_path):
            raise FileNotFoundError(f"Could not find {lib_path}")

        self.lib = ctypes.CDLL(lib_path)

        # Setup Argtypes
        self.lib.init_capture.argtypes = [
            ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32)
        ]
        self.lib.start_stream.argtypes = [
            ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_int32), ctypes.c_int32, ctypes.c_int32,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32
        ]

        self.full_w = ctypes.c_int32()
        self.full_h = ctypes.c_int32()
        result = self.lib.init_capture(ctypes.byref(self.full_w), ctypes.byref(self.full_h))

        if result == 0:
            raise RuntimeError("init_capture failed: could not detect display.")
        if self.full_w.value <= 0 or self.full_h.value <= 0:
            raise RuntimeError(
                f"init_capture returned invalid dimensions: "
                f"{self.full_w.value}x{self.full_h.value}"
            )

        import pyautogui
        sw, sh = pyautogui.size()

        if sw <= 0 or sh <= 0:
            raise RuntimeError(f"pyautogui returned invalid screen size: {sw}x{sh}")

        self.scale = self.full_w.value / sw
        # Store logical screen dimensions for bounds checking
        self.logical_w = sw
        self.logical_h = sh

        # Pre-allocate one large reusable buffer
        self.max_size = (self.full_w.value * 4 + 128) * (self.full_h.value + 64)
        self._buffer = np.zeros(self.max_size, dtype=np.uint8)
        self._ptr = self._buffer.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8))

        self._counter = ctypes.c_uint64(0)
        self._bpr = ctypes.c_int32(0)
        self.running = False
        self._current_region = None
        self._view = None
        self._active_slice = None

    # ------------------------------------------------------------------
    # Region validation
    # ------------------------------------------------------------------

    def _validate_and_clamp_region(self, region: dict, clamp: bool = False) -> dict:
        """
        Validate a region dict and optionally clamp it to screen bounds.

        Parameters
        ----------
        region : dict
            Must contain keys: top, left, width, height (all numeric).
        clamp : bool
            If True, silently clamp out-of-bounds values instead of raising.
            A warning is still issued so callers are aware.

        Returns
        -------
        dict
            A validated (and possibly clamped) copy of the region.

        Raises
        ------
        RegionError
            If any value is invalid and clamp=False.
        TypeError
            If required keys are missing or values are non-numeric.
        """
        required_keys = ("top", "left", "width", "height")
        for k in required_keys:
            if k not in region:
                raise TypeError(f"Region dict is missing required key: '{k}'")
            if not isinstance(region[k], (int, float)):
                raise TypeError(
                    f"Region['{k}'] must be numeric, got {type(region[k]).__name__}"
                )

        top    = region["top"]
        left   = region["left"]
        width  = region["width"]
        height = region["height"]

        # ── 1. Reject NaN / Inf ──────────────────────────────────────────
        for name, val in (("top", top), ("left", left), ("width", width), ("height", height)):
            if not np.isfinite(val):
                raise RegionError(f"Region['{name}'] is not finite: {val}")

        # ── 2. Negative / zero dimensions ────────────────────────────────
        if width <= 0:
            raise RegionError(f"Region width must be > 0, got {width}")
        if height <= 0:
            raise RegionError(f"Region height must be > 0, got {height}")

        # ── 3. Origin completely outside the screen ───────────────────────
        if left >= self.logical_w:
            raise RegionError(
                f"Region left={left} is beyond screen width={self.logical_w}"
            )
        if top >= self.logical_h:
            raise RegionError(
                f"Region top={top} is beyond screen height={self.logical_h}"
            )
        if left < 0 or top < 0:
            if clamp:
                warnings.warn(
                    f"Region origin ({left}, {top}) is negative; clamping to (0, 0).",
                    stacklevel=3,
                )
                left  = max(0, left)
                top   = max(0, top)
            else:
                raise RegionError(
                    f"Region origin ({left}, {top}) is negative. "
                    "Pass clamp=True to clamp automatically."
                )

        # ── 4. Region extends beyond screen edges ─────────────────────────
        right  = left + width
        bottom = top  + height

        if right > self.logical_w or bottom > self.logical_h:
            if clamp:
                clamped_w = min(width,  self.logical_w - left)
                clamped_h = min(height, self.logical_h - top)
                warnings.warn(
                    f"Region ({left},{top},{width},{height}) extends beyond "
                    f"screen ({self.logical_w}x{self.logical_h}); "
                    f"clamping to ({left},{top},{clamped_w},{clamped_h}).",
                    stacklevel=3,
                )
                width  = clamped_w
                height = clamped_h
            else:
                raise RegionError(
                    f"Region right={right} / bottom={bottom} exceeds "
                    f"screen {self.logical_w}x{self.logical_h}. "
                    "Pass clamp=True to clamp automatically."
                )

        # ── 5. Minimum pixel size after scaling ───────────────────────────
        p_w = int(width  * self.scale)
        p_h = int(height * self.scale)
        if p_w < 1 or p_h < 1:
            raise RegionError(
                f"Region {width}x{height} maps to {p_w}x{p_h} physical pixels "
                "(too small to capture)."
            )

        # ── 6. Buffer overflow guard ──────────────────────────────────────
        #    Must use the SAME padding formula as max_size in __init__:
        #    (full_w * 4 + 128) * (full_h + 64)
        #    Any valid on-screen region (p_w <= full_w, p_h <= full_h)
        #    is guaranteed to fit.  Only truly oversized physical dims fail.
        estimated_max = (p_w * 4 + 128) * (p_h + 64)
        if estimated_max > self.max_size:
            raise RegionError(
                f"Physical region {p_w}x{p_h} needs ~{estimated_max} bytes "
                f"but only {self.max_size} bytes were pre-allocated "
                f"(screen: {self.full_w.value}x{self.full_h.value}). "
                "This indicates an unexpected scale factor or display config."
            )

        return {"top": top, "left": left, "width": width, "height": height}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()

    def stop(self):
        if self.running:
            self.lib.stop_stream()
            self.running = False

    def grab(self, region=None, clamp=False):
        """
        Capture a screen region.

        Parameters
        ----------
        region : dict or None
            Keys: top, left, width, height (in logical/CSS pixels).
            None captures the full screen.
        clamp : bool
            Silently clamp out-of-bounds regions instead of raising.

        Returns
        -------
        np.ndarray  shape (H, W, 4)  dtype uint8  channels: BGRA
        """
        if region is None:
            region = {
                "top": 0, "left": 0,
                "width": self.logical_w, "height": self.logical_h,
            }

        # Validate (and optionally clamp) before touching the stream
        region = self._validate_and_clamp_region(region, clamp=clamp)

        if region != self._current_region:
            p_left = int(region["left"]   * self.scale)
            p_top  = int(region["top"]    * self.scale)
            p_w    = int(region["width"]  * self.scale)
            p_h    = int(region["height"] * self.scale)

            if self.running:
                self.lib.stop_stream()

            self._counter.value = 0
            self._bpr.value = 0

            result = self.lib.start_stream(
                self._ptr, ctypes.byref(self._counter), ctypes.byref(self._bpr),
                p_left, p_top, p_w, p_h, self.max_size
            )
            if result == 0:
                raise RuntimeError(
                    f"start_stream failed for region {region} "
                    f"(physical: {p_w}x{p_h} at {p_left},{p_top})"
                )

            self.running = True
            self._current_region = region.copy()

            # Wait for the first real frame (with timeout)
            deadline = time.monotonic() + 5.0
            while self._counter.value == 0:
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        "Timed out waiting for first frame. "
                        "Check screen recording permissions."
                    )
                time.sleep(0.001)

            stride = self._bpr.value
            if stride <= 0:
                raise RuntimeError(
                    f"Invalid bytes-per-row={stride} reported by stream."
                )

            self._view = self._buffer[: p_h * stride].reshape((p_h, stride))
            self._active_slice = (
                self._view[:, : p_w * 4]
                .view(np.uint8)
                .reshape(p_h, p_w, 4)
            )

        return self._active_slice