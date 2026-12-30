"""Image-dependent pair potential (IDPP) interpolation for NEB initial paths.

Clean-room implementation of the method of

    S. Smidstrup, A. Pedersen, K. Stokbro and H. Jonsson,
    "Improved initial guess for minimum energy path calculations",
    J. Chem. Phys. 140, 214106 (2014)

Given two endpoint structures, the missing interior images of a band are
relaxed on an *image-dependent pair potential*: the target distance between
atoms a and b in image i is the straight-line interpolation of their distances
in the first and the last image, and each interior image minimises

    E_i = sum_{a<b} (d_ab - d_target_ab(i))^2 / d_ab^4

with the two endpoints held fixed.  The physical potential is never evaluated
- IDPP only produces a better initial guess than linear interpolation; the
result is written as ordinary XYZ files and used as the ``&REPLICA`` images of
a ``RUN_TYPE BAND`` calculation.  That works with any CP2K version, including
2026.2 (CP2K's own ``&MOTION/&BAND/INTERPOLATION_METHOD`` / IDPP exists only
in the development trunk).

Why not import ASE's implementation: ASE is LGPL-2.1-or-later, this project is
MIT and is also shipped as a PyInstaller executable - embedding LGPL code in
it would bring licence obligations.  The equations above are from the paper;
this module is written from them, not copied from ASE.

``interpolate(..., method="S_IDPP")`` selects the *sequential* variant: the
interior images are grown inward from the two endpoints, relaxing the growing
band on the IDPP surface (with spring coupling and NEB-nudged forces) - the
same procedure CP2K trunk's ``&MOTION/&BAND/INTERPOLATION_METHOD S_IDPP``
uses.  The default ``LI_IDPP`` relaxes every interior image on its own IDPP
surface from the straight-line starting guess.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .structures import Atom, Structure

#: largest pairwise force the relaxation may apply (keeps the minimiser sane
#: when the linear starting guess puts two atoms exactly on top of each other)
FORCE_CAP = 1.0


class IdppCancelled(Exception):
    """The ``cancel`` callback of :func:`interpolate` asked to stop."""


@dataclass
class IdppResult:
    """The interpolated band (endpoints included) and the relaxation record."""

    images: list[Structure] = field(default_factory=list)
    #: final IDPP energy of each interior image, in order
    energies: list[float] = field(default_factory=list)
    #: largest residual pairwise force of each interior image
    max_forces: list[float] = field(default_factory=list)
    #: FIRE iterations used for each interior image
    steps: list[int] = field(default_factory=list)
    #: lattice shifts (na, nb, nc) applied to the atoms of END to bring them
    #: into the periodic image nearest to START; empty when no cell was given
    shifts: list[tuple[int, int, int]] = field(default_factory=list)
    #: largest change of an atom-pair distance between the (unwrapped) endpoints
    max_pair_change: float = 0.0


def _pairs(x: list[list[float]]):
    """``(i, j, dx, dy, dz, d)`` for every atom pair with ``i < j``."""
    out = []
    n = len(x)
    for i in range(n):
        xi, yi, zi = x[i]
        for j in range(i + 1, n):
            dx = x[j][0] - xi
            dy = x[j][1] - yi
            dz = x[j][2] - zi
            out.append((i, j, dx, dy, dz, math.sqrt(dx * dx + dy * dy + dz * dz)))
    return out


def _distances(x: list[list[float]]) -> list[float]:
    return [pair[5] for pair in _pairs(x)]


def _energy_forces(x: list[list[float]], target: list[float]):
    """IDPP energy and forces ``F = -dE/dx`` of one image.

    For the pair (i, j) with ``D = r_j - r_i``, ``d = |D|`` and
    ``dd = d - target``:

        E_ij = dd^2 / d^4
        F_i  = 2 dd (2 target - d) / d^6 * D

    (and ``F_j = -F_i``).  The magnitude is capped at :data:`FORCE_CAP` so the
    minimiser survives an exact overlap in the linear starting guess.
    """
    n = len(x)
    forces = [[0.0, 0.0, 0.0] for _ in range(n)]
    energy = 0.0
    index = 0
    for i in range(n - 1):
        xi, yi, zi = x[i]
        fi = forces[i]
        for j in range(i + 1, n):
            xj, yj, zj = x[j]
            dx = xj - xi
            dy = yj - yi
            dz = zj - zi
            t = target[index]
            index += 1
            d = math.sqrt(dx * dx + dy * dy + dz * dz)
            if d > 1e-9:
                inv = 1.0 / d
                ux, uy, uz = dx * inv, dy * inv, dz * inv
                ds = d
            else:
                # exactly on top of each other: any direction is as good as
                # any other; the force below is repulsive because 0 < target
                ux, uy, uz = 1.0, 0.0, 0.0
                ds = 1e-9
            dd = ds - t
            ds2 = ds * ds
            energy += dd * dd / (ds2 * ds2)
            magnitude = 2.0 * dd * (2.0 * t - ds) / (ds2 * ds2 * ds)
            if magnitude > FORCE_CAP:
                magnitude = FORCE_CAP
            elif magnitude < -FORCE_CAP:
                magnitude = -FORCE_CAP
            fx = magnitude * ux
            fy = magnitude * uy
            fz = magnitude * uz
            fi[0] += fx
            fi[1] += fy
            fi[2] += fz
            fj = forces[j]
            fj[0] -= fx
            fj[1] -= fy
            fj[2] -= fz
    return energy, forces


def _max_force(forces: list[list[float]]) -> float:
    return max(math.sqrt(f[0] * f[0] + f[1] * f[1] + f[2] * f[2]) for f in forces)


def _relax(positions: list[list[float]], target: list[float], *,
           max_steps: int, fmax: float):
    """Relax one image on its IDPP surface with the FIRE minimiser.

    FIRE (Bitzek et al., Phys. Rev. Lett. 97, 170201 (2006)) is a damped
    dynamics scheme: velocities follow the force, and the time step grows
    while the motion is downhill (power = F . v > 0) and is cut when it is
    uphill.  In these units (positions in Angstrom, the IDPP force has units
    of 1/Angstrom^3) a time step of order 1 moves an atom by roughly the force
    magnitude per iteration, which is a sensible scale.
    """
    n = len(positions)
    x = [list(p) for p in positions]
    v = [[0.0, 0.0, 0.0] for _ in range(n)]
    dt = 1.0
    dt_max, dt_min = 5.0, 0.001
    alpha, alpha0 = 0.1, 0.1
    n_positive, n_min = 0, 5
    f_inc, f_dec, f_alpha = 1.1, 0.5, 0.99

    energy, forces = _energy_forces(x, target)
    max_force = _max_force(forces)
    steps = 0
    for _ in range(max_steps):
        if max_force <= fmax:
            break
        power = sum(forces[k][c] * v[k][c]
                    for k in range(n) for c in range(3))
        if power > 0.0:
            n_positive += 1
            if n_positive > n_min:
                dt = min(dt * f_inc, dt_max)
                alpha *= f_alpha
        else:
            n_positive = 0
            dt = max(dt * f_dec, dt_min)
            alpha = alpha0
            for k in range(n):
                v[k] = [0.0, 0.0, 0.0]
        for k in range(n):
            fk, vk = forces[k], v[k]
            vk[0] += dt * fk[0]
            vk[1] += dt * fk[1]
            vk[2] += dt * fk[2]
        if power > 0.0:
            v_norm = math.sqrt(sum(v[k][c] * v[k][c]
                                   for k in range(n) for c in range(3)))
            f_norm = math.sqrt(sum(forces[k][c] * forces[k][c]
                                   for k in range(n) for c in range(3)))
            if v_norm > 0.0 and f_norm > 0.0:
                for k in range(n):
                    fk, vk = forces[k], v[k]
                    vk[0] = (1.0 - alpha) * vk[0] + alpha * v_norm * fk[0] / f_norm
                    vk[1] = (1.0 - alpha) * vk[1] + alpha * v_norm * fk[1] / f_norm
                    vk[2] = (1.0 - alpha) * vk[2] + alpha * v_norm * fk[2] / f_norm
        for k in range(n):
            vk = v[k]
            x[k][0] += dt * vk[0]
            x[k][1] += dt * vk[1]
            x[k][2] += dt * vk[2]
        steps += 1
        energy, forces = _energy_forces(x, target)
        max_force = _max_force(forces)
    return x, energy, max_force, steps


# --------------------------------------------------------------------------- #
# sequential IDPP (S-IDPP): grow the images inward from the endpoints instead
# of relaxing every image at once from the straight-line guess.  Same method
# as CP2K trunk's &MOTION/&BAND/INTERPOLATION_METHOD S_IDPP, reimplemented in
# pure Python (clean-room - the Fortran source was only read for the method;
# cp2kbuild is MIT and must not embed LGPL/third-party code).
# --------------------------------------------------------------------------- #

#: regularises pair distances in the S-IDPP springs/objectives (angstrom)
SOFT_RADIUS = 0.01
_SIDPP_TIMESTEP = 0.10
_SIDPP_MAX_STEP = 0.04


def _vsub(a, b):
    return [[a[i][c] - b[i][c] for c in range(3)] for i in range(len(a))]


def _vadd(a, b):
    return [[a[i][c] + b[i][c] for c in range(3)] for i in range(len(a))]


def _vscale(a, factor):
    return [[a[i][c] * factor for c in range(3)] for i in range(len(a))]


def _vnorm(a):
    return math.sqrt(sum(c * c for atom in a for c in atom))


def _vdot(a, b):
    return sum(a[i][c] * b[i][c] for i in range(len(a)) for c in range(3))


def _band_tangent(prev, cur, nxt, energies, weighted=False):
    """Normalised NEB tangent at ``cur`` (energy-weighted, like S-IDPP)."""
    backward = _vsub(cur, prev)
    forward = _vsub(nxt, cur)
    nb = _vnorm(backward)
    nf = _vnorm(forward)
    if nb > 0.0:
        backward = _vscale(backward, 1.0 / nb)
    if nf > 0.0:
        forward = _vscale(forward, 1.0 / nf)
    first, middle, last = energies
    if not weighted and last > middle > first:
        tangent = forward
    elif not weighted and last < middle < first:
        tangent = backward
    else:
        w_forward = abs(last - middle)
        w_backward = abs(middle - first)
        if last > first:
            tangent = _vadd(_vscale(forward, max(w_forward, w_backward)),
                            _vscale(backward, min(w_forward, w_backward)))
        elif last < first:
            tangent = _vadd(_vscale(forward, min(w_forward, w_backward)),
                            _vscale(backward, max(w_forward, w_backward)))
        else:
            tangent = _vadd(forward, backward)
    nt = _vnorm(tangent)
    if nt > 0.0:
        return _vscale(tangent, 1.0 / nt)
    if nf > 0.0:
        return forward
    return backward


def _relax_band(band, fractions, springs, d0, d1, *, fmax, max_steps,
                front_indices=None, cancel=None):
    """Relax an active S-IDPP band (``band[0]``/``band[-1]`` are anchors).

    ``fractions[i]`` is the image's position in the final segment and its
    target pair distances are ``d0 + fraction * (d1 - d0)``.  The force on
    each interior image is the NEB-nudged one: the part of the IDPP force
    perpendicular to the path tangent plus the spring force along it.
    Returns ``(converged, energies, force_max, iterations)``.
    """
    m = len(band)
    n_atoms = len(band[0])
    velocity = [[[0.0, 0.0, 0.0] for _ in range(n_atoms)] for _ in range(m)]
    band_targets = [[a + fractions[i] * (b - a) for a, b in zip(d0, d1)]
                    for i in range(m)]
    energies = [0.0] * m
    force_max = [0.0] * m
    converged = False
    iterations = 0
    for iteration in range(max_steps + 1):
        if cancel is not None and cancel():
            raise IdppCancelled()
        idpp_forces = []
        for i in range(m):
            energy, forces = _energy_forces(band[i], band_targets[i])
            energies[i] = energy
            idpp_forces.append(forces)
        nudged = [None] * m
        force_max = [0.0] * m
        for i in range(1, m - 1):
            tangent = _band_tangent(band[i - 1], band[i], band[i + 1],
                                    energies[i - 1:i + 2], weighted=False)
            backward = _vnorm(_vsub(band[i], band[i - 1]))
            forward = _vnorm(_vsub(band[i + 1], band[i]))
            fi = idpp_forces[i]
            coeff = (springs[i] * forward - springs[i - 1] * backward
                     - _vdot(fi, tangent))
            force = [[fi[k][c] + coeff * tangent[k][c] for c in range(3)]
                     for k in range(n_atoms)]
            nudged[i] = force
            force_max[i] = _max_force(force)
        if front_indices is None:
            converged = (not m > 2) or max(force_max[1:m - 1]) <= fmax
        else:
            a, b = front_indices
            converged = min(force_max[a], force_max[b]) <= fmax
        if converged or iteration == max_steps:
            break
        iterations += 1
        for i in range(1, m - 1):
            f = nudged[i]
            v = velocity[i]
            for k in range(n_atoms):
                for c in range(3):
                    v[k][c] += _SIDPP_TIMESTEP * f[k][c]
            power = _vdot(v, f)
            f2 = _vdot(f, f)
            if power > 0.0 and f2 > 0.0:
                v = _vscale(v, power / f2)
                vmax = max(math.sqrt(v[k][0] ** 2 + v[k][1] ** 2 + v[k][2] ** 2)
                           for k in range(n_atoms))
                step = min(_SIDPP_TIMESTEP,
                           _SIDPP_MAX_STEP / vmax) if vmax > 0 else _SIDPP_TIMESTEP
                band[i] = _vadd(band[i], _vscale(v, step))
                velocity[i] = _vscale(v, step / _SIDPP_TIMESTEP)
            else:
                velocity[i] = [[0.0, 0.0, 0.0] for _ in range(n_atoms)]
    return converged, energies, force_max, iterations


def _perturb_short_contacts(image, x0, x1, d0, d1):
    """Break the symmetry of overlapping or collinearly exchanging pairs.

    Same idea as CP2K trunk's ``perturb_short_contacts`` in S-IDPP: a pair
    that starts and ends on opposite sides (pair vectors almost antiparallel)
    and is closer than half its smaller anchor distance would stay on the
    tangent of the path and collide in a middle image.  Such a pair is nudged
    a little sideways (perpendicular to its start vector) so the relaxation
    can route it around.
    """
    n = len(image)
    pair = 0
    for ia in range(n - 1):
        for ib in range(ia + 1, n):
            delta = [image[ia][c] - image[ib][c] for c in range(3)]
            r = math.sqrt(sum(c * c for c in delta))
            smallest = min(d0[pair], d1[pair])
            start_vec = [x0[ia][c] - x0[ib][c] for c in range(3)]
            end_vec = [x1[ia][c] - x1[ib][c] for c in range(3)]
            if r >= SOFT_RADIUS:
                if r >= 0.5 * smallest:
                    pair += 1
                    continue
                dot = sum(start_vec[c] * end_vec[c] for c in range(3))
                if dot > -0.999 * d0[pair] * d1[pair]:
                    pair += 1
                    continue
            dim_min = min(range(3), key=lambda c: abs(start_vec[c]))
            direction = [0.0, 0.0, 0.0]
            direction[dim_min] = 1.0
            nstart = math.sqrt(sum(c * c for c in start_vec))
            if nstart > SOFT_RADIUS:
                unit = [c / nstart for c in start_vec]
                proj = sum(direction[c] * unit[c] for c in range(3))
                direction = [direction[c] - proj * unit[c] for c in range(3)]
            nd = math.sqrt(sum(c * c for c in direction))
            if nd > 0.0:
                shift = [c * (3.0 * SOFT_RADIUS) / nd for c in direction]
                image[ia] = [image[ia][c] + shift[c] for c in range(3)]
                image[ib] = [image[ib][c] - shift[c] for c in range(3)]
            pair += 1


def _s_idpp(x0, x1, count, d0, d1, *, fmax, max_steps, progress=None,
            cancel=None):
    """Grow the band inward from both endpoints (sequential IDPP).

    Returns ``(interior coordinates, energies, max forces, iterations)``.
    """
    if count <= 2:
        return [], [], [], 0
    path: list = [None] * count
    path[0] = x0
    path[count - 1] = x1
    if count == 3:
        path[1] = [[0.5 * (x0[i][c] + x1[i][c]) for c in range(3)]
                   for i in range(len(x0))]
        _perturb_short_contacts(path[1], x0, x1, d0, d1)
        left = right = 1
    else:
        step_vector = _vscale(_vsub(x1, x0), 1.0 / (count - 1))
        path[1] = _vadd(x0, step_vector)
        path[count - 2] = _vsub(x1, step_vector)
        _perturb_short_contacts(path[1], x0, x1, d0, d1)
        _perturb_short_contacts(path[count - 2], x0, x1, d0, d1)
        left, right = 1, count - 2
    total_iters = 0
    if progress is not None:
        progress(0.0)
    while True:
        if cancel is not None and cancel():
            raise IdppCancelled()
        if count == 3:
            band_index = [0, 1, 2]
            left_band = 1
        else:
            band_index = list(range(0, left + 1)) + list(range(right, count))
            left_band = left          # band position of last image grown from the left
        band = [path[k] for k in band_index]
        m = len(band)
        fractions = [k / (count - 1) for k in band_index]
        complete = m == count
        springs = [1.0] * (m - 1)
        front_indices = None
        if not complete:
            total = sum(_vnorm(_vsub(band[i + 1], band[i]))
                        for i in range(m - 1))
            spacing = total / (count - 1)
            gap = _vnorm(_vsub(band[left_band + 1], band[left_band]))
            springs[left_band] = spacing / max(SOFT_RADIUS, gap, spacing)
            front_indices = (left_band, left_band + 1)
        converged, energies, force_max, iters = _relax_band(
            band, fractions, springs, d0, d1, fmax=fmax,
            max_steps=max_steps, front_indices=front_indices, cancel=cancel)
        total_iters += iters
        for j, k in enumerate(band_index):
            path[k] = band[j]
        if progress is not None:
            interior_total = max(1, count - 2)
            filled = (0 if count == 3 else left + (count - 1 - right))
            progress(min(1.0, filled / interior_total))
        if complete:
            break
        # grow one image on the front that is closer to converged
        if force_max[left_band] <= force_max[left_band + 1]:
            front = left_band
            total = sum(_vnorm(_vsub(band[i + 1], band[i]))
                        for i in range(m - 1))
            spacing = total / (count - 1)
            gap = _vnorm(_vsub(band[left_band + 1], band[left_band]))
            step = min(spacing, 0.5 * gap)
            tangent = _band_tangent(band[front - 1], band[front],
                                    band[front + 1],
                                    energies[front - 1:front + 2], weighted=True)
            left += 1
            path[left] = _vadd(band[front], _vscale(tangent, step))
            _perturb_short_contacts(path[left], x0, x1, d0, d1)
        else:
            front = left_band + 1
            total = sum(_vnorm(_vsub(band[i + 1], band[i]))
                        for i in range(m - 1))
            spacing = total / (count - 1)
            gap = _vnorm(_vsub(band[left_band + 1], band[left_band]))
            step = min(spacing, 0.5 * gap)
            tangent = _band_tangent(band[front - 1], band[front],
                                    band[front + 1],
                                    energies[front - 1:front + 2], weighted=True)
            right -= 1
            path[right] = _vsub(band[front], _vscale(tangent, step))
            _perturb_short_contacts(path[right], x0, x1, d0, d1)
    interior = path[1:count - 1]
    energies_out = []
    forces_out = []
    for k in range(1, count - 1):
        fraction = k / (count - 1)
        targets = [a + fraction * (b - a) for a, b in zip(d0, d1)]
        energy, forces = _energy_forces(path[k], targets)
        energies_out.append(energy)
        forces_out.append(_max_force(forces))
    if progress is not None:
        progress(1.0)
    return interior, energies_out, forces_out, total_iters


def interpolate(start: Structure, end: Structure, images: int, *, cell=None,
                method: str = "LI_IDPP",
                max_steps: int = 1000, fmax: float = 0.05,
                progress=None, cancel=None) -> IdppResult:
    """Interpolate ``images - 2`` interior images between the two endpoints.

    Both endpoints must have the same atoms in the same order (same symbols);
    their cells are not changed (NEB needs a common cell; the tool writes one
    ``&CELL`` for the whole band).  ``images`` counts the endpoints, so it
    must be >= 2.  Returns the endpoint copies plus the relaxed interior
    images, in path order.

    ``cell`` (a :class:`~cp2kbuild.structures.Cell`, or None) makes the
    interpolation periodic-aware: every atom of END first moves into the
    periodic image nearest to its position in START.  CP2K's fixed-cell NEB
    wants the images in one consistent, unwrapped frame, and the plain
    Cartesian distance matrix cannot otherwise tell a wrapped atom from one
    that really jumped a lattice vector: a product atom wrapped across the box
    would look ~one cell away, the IDPP targets would be interpolated between
    e.g. 1.4 and 11 A, and the intermediate images would be nonsense.
    """
    try:
        count = int(images)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"镜像数必须是整数：{images!r}") from exc
    if count < 2:
        raise ValueError(f"镜像数至少是 2（含两端），收到 {count}")
    if start.n_atoms() != end.n_atoms():
        raise ValueError(
            f"两端原子数不同（{start.n_atoms()} 对 {end.n_atoms()}）："
            "IDPP 需要同样的原子、同样的顺序")
    for index, (a, b) in enumerate(zip(start.atoms, end.atoms), start=1):
        if a.symbol != b.symbol:
            raise ValueError(
                f"第 {index} 个原子元素不同（{a.symbol} 对 {b.symbol}）："
                "IDPP 需要两端原子顺序一致")
    x0 = [list(atom.position) for atom in start.atoms]
    x1 = [list(atom.position) for atom in end.atoms]
    shifts: list[tuple[int, int, int]] = []
    if cell is not None:
        for i in range(len(x0)):
            diff = [x1[i][k] - x0[i][k] for k in range(3)]
            take = tuple(int(round(value))
                         for value in cell.to_fractional(diff))
            if take != (0, 0, 0):
                shift = cell.to_cartesian(take)
                x1[i] = [x1[i][k] - shift[k] for k in range(3)]
            shifts.append(take)
    d0 = _distances(x0)
    d1 = _distances(x1)
    max_pair_change = (max(abs(b - a) for a, b in zip(d0, d1))
                       if d0 else 0.0)

    def structure(x, number):
        atoms = [Atom(atom.symbol, pos[0], pos[1], pos[2], atom.label)
                 for atom, pos in zip(start.atoms, x)]
        return Structure(
            atoms=atoms, cell=start.cell, periodic=start.periodic,
            comment=(f"IDPP image {number}/{count}: pair distances linearly "
                     "interpolated and relaxed on the IDPP surface "
                     "(Smidstrup et al., JCP 140, 214106 (2014))"))

    result = IdppResult(images=[structure(x0, 1)], shifts=shifts,
                        max_pair_change=max_pair_change)
    chosen = str(method or "LI_IDPP").upper().replace("-", "_")
    if chosen in ("S_IDPP", "SIDPP", "SEQUENTIAL"):
        interior, band_energies, band_forces, iterations = _s_idpp(
            x0, x1, count, d0, d1, fmax=fmax, max_steps=max_steps,
            progress=progress, cancel=cancel)
        for j, coords in enumerate(interior):
            result.images.append(structure(coords, j + 2))
        result.images.append(structure(x1, count))
        result.energies = list(band_energies)
        result.max_forces = list(band_forces)
        result.steps = [iterations]
        return result
    if chosen not in ("LI_IDPP", "IDPP", "LINEAR"):
        raise ValueError(
            f"未知的 IDPP 方法 {method!r}（可选 LI_IDPP / S_IDPP）")
    for k in range(1, count - 1):
        if cancel is not None and cancel():
            raise IdppCancelled()
        t = k / (count - 1)
        target = [a + t * (b - a) for a, b in zip(d0, d1)]
        x = [[x0[i][c] + t * (x1[i][c] - x0[i][c]) for c in range(3)]
             for i in range(len(x0))]
        x, energy, max_force, steps = _relax(
            x, target, max_steps=max_steps, fmax=fmax)
        result.images.append(structure(x, k + 1))
        result.energies.append(energy)
        result.max_forces.append(max_force)
        result.steps.append(steps)
        if progress is not None:
            progress(k / (count - 1))
    result.images.append(structure(x1, count))
    if progress is not None:
        progress(1.0)
    return result
