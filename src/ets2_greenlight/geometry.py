"""ETS2 / SCS world coordinate and quaternion geometry helpers.

Verified against ETS2LA/plugin (`src/prism/common.cpp`) and ETS2LA/telemetry (`TELEMETRY.md`):
- World space is right-handed Y-up: -Z = North, +Z = South, +X = East, -X = West, +Y = Up.
- Global position from placement_t: (cx * 512 + pos.x, pos.y, cz * 512 + pos.z).
- SCS heading is in turns [0, 1), counterclockwise seen from above (+Y):
    heading = 0.00 -> North (0, -1)
    heading = 0.25 -> West  (-1, 0)
    heading = 0.50 -> South (0, +1)
    heading = 0.75 -> East  (+1, 0)
  Therefore forward_xz = (-sin(2*pi*h), -cos(2*pi*h)), right_xz = (cos(2*pi*h), -sin(2*pi*h)).
"""

from __future__ import annotations

import math


def global_position(local_x: float, local_y: float, local_z: float, cx: int, cz: int) -> tuple[float, float, float]:
    """Combine ETS2 sector indices (cx, cz) and local coordinates into world meters."""
    return (cx * 512.0 + local_x, local_y, cz * 512.0 + local_z)


def heading_turns_to_forward_xz(heading_turns: float) -> tuple[float, float]:
    """Return unit forward vector (fx, fz) in XZ plane for SCS heading in turns."""
    angle = heading_turns * 2.0 * math.pi
    return (-math.sin(angle), -math.cos(angle))


def heading_turns_to_right_xz(heading_turns: float) -> tuple[float, float]:
    """Return unit right-hand vector (rx, rz) in XZ plane for SCS heading in turns."""
    fx, fz = heading_turns_to_forward_xz(heading_turns)
    # Cross product of forward (fx, 0, fz) with up (0, 1, 0) in right-handed Y-up:
    # forward x up = (-fz, 0, fx). Check: North (0, -1) -> (+1, 0) East. Correct!
    return (-fz, fx)


def rotate_vec3_by_quat(
    vx: float,
    vy: float,
    vz: float,
    qw: float,
    qx: float,
    qy: float,
    qz: float,
) -> tuple[float, float, float]:
    """Rotate vector (vx, vy, vz) by quaternion (qw, qx, qy, qz), matching prism/common.cpp."""
    x2 = qx + qx
    y2 = qy + qy
    z2 = qz + qz

    wx2 = qw * x2
    wy2 = qw * y2
    wz2 = qw * z2
    xx2 = qx * x2
    xy2 = qx * y2
    xz2 = qx * z2
    yy2 = qy * y2
    yz2 = qy * z2
    zz2 = qz * z2

    rx = vx * (1.0 - yy2 - zz2) + vy * (xy2 - wz2) + vz * (xz2 + wy2)
    ry = vx * (xy2 + wz2) + vy * (1.0 - xx2 - zz2) + vz * (yz2 - wx2)
    rz = vx * (xz2 - wy2) + vy * (yz2 + wx2) + vz * (1.0 - xx2 - yy2)
    return (rx, ry, rz)


def quat_norm(qw: float, qx: float, qy: float, qz: float) -> float:
    return math.sqrt(qw * qw + qx * qx + qy * qy + qz * qz)


def semaphore_direction_xz(
    qw: float,
    qx: float,
    qy: float,
    qz: float,
    axis: str = "-z",
) -> tuple[float, float]:
    """Compute normalized horizontal XZ direction of a semaphore along its local axis."""
    vz = -1.0 if axis == "-z" else 1.0
    rx, _, rz = rotate_vec3_by_quat(0.0, 0.0, vz, qw, qx, qy, qz)
    length = math.hypot(rx, rz)
    if length < 1e-6:
        return (0.0, 0.0)
    return (rx / length, rz / length)


def angle_between_xz_deg(ax: float, az: float, bx: float, bz: float) -> float:
    """Return unsigned angle in degrees [0, 180] between two 2D XZ vectors."""
    la = math.hypot(ax, az)
    lb = math.hypot(bx, bz)
    if la < 1e-6 or lb < 1e-6:
        return 180.0
    dot = max(-1.0, min(1.0, (ax * bx + az * bz) / (la * lb)))
    return math.degrees(math.acos(dot))


def signed_turn_angle_deg(ax: float, az: float, bx: float, bz: float) -> float:
    """Signed turn angle from vector A to B in XZ plane (+right, -left in ETS2 Y-up)."""
    la = math.hypot(ax, az)
    lb = math.hypot(bx, bz)
    if la < 1e-6 or lb < 1e-6:
        return 0.0
    ax_n, az_n = ax / la, az / la
    bx_n, bz_n = bx / lb, bz / lb
    dot = max(-1.0, min(1.0, ax_n * bx_n + az_n * bz_n))
    # Right vector of A is (-az_n, ax_n). Dot(B, right_A) > 0 means B is to the right of A.
    right_dot = bx_n * (-az_n) + bz_n * ax_n
    return math.degrees(math.atan2(right_dot, dot))


def relative_longitudinal_lateral(
    origin_x: float,
    origin_z: float,
    forward_x: float,
    forward_z: float,
    target_x: float,
    target_z: float,
) -> tuple[float, float, float]:
    """Project target onto vehicle frame: returns (ahead_m, lateral_m_right_pos, distance_m)."""
    dx = target_x - origin_x
    dz = target_z - origin_z
    ahead = dx * forward_x + dz * forward_z
    right_x, right_z = -forward_z, forward_x
    lateral = dx * right_x + dz * right_z
    dist = math.hypot(dx, dz)
    return (ahead, lateral, dist)


def yaw_quat_from_heading_turns(heading_turns: float) -> tuple[float, float, float, float]:
    """Helper for tests: build unit quaternion rotating local -Z to heading_turns."""
    half = heading_turns * math.pi
    return (math.cos(half), 0.0, math.sin(half), 0.0)
