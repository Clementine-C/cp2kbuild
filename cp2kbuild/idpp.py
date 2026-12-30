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
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .structures import Atom, Structure

#: largest pairwise force the relaxation may apply (keeps the minimiser sane
#: when the linear starting guess puts two atoms exactly on top of each other)
FORCE_CAP = 1.0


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
    for (i, j, dx, dy, dz, d), t in zip(_pairs(x), target):
        if d > 1e-9:
            ux, uy, uz = dx / d, dy / d, dz / d
            ds = d
        else:
            # exactly on top of each other: any direction is as good as any
            # other; the force below is repulsive because 0 < target
            ux, uy, uz = 1.0, 0.0, 0.0
            ds = 1e-9
        dd = ds - t
        energy += dd * dd / (ds ** 4)
        magnitude = 2.0 * dd * (2.0 * t - ds) / (ds ** 5)
        if magnitude > FORCE_CAP:
            magnitude = FORCE_CAP
        elif magnitude < -FORCE_CAP:
            magnitude = -FORCE_CAP
        fi = forces[i]
        fj = forces[j]
        fi[0] += magnitude * ux
        fi[1] += magnitude * uy
        fi[2] += magnitude * uz
        fj[0] -= magnitude * ux
        fj[1] -= magnitude * uy
        fj[2] -= magnitude * uz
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


def interpolate(start: Structure, end: Structure, images: int, *, cell=None,
                max_steps: int = 300, fmax: float = 0.05) -> IdppResult:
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
    for k in range(1, count - 1):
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
    result.images.append(structure(x1, count))
    return result
