import warnings


def get_c_rate_points(obj, capacity, name="charging_curve", label=None):
    """ Get curve points in C from <name>_c_rate or absolute <name> (kW) and capacity.

    An absolute curve is deprecated: it is converted with a warning showing the converted curve.

    :param obj: vehicle type or battery info
    :type obj: dict
    :param capacity: capacity in kWh (None: unknown)
    :type capacity: numeric
    :param name: charging_curve or discharge_curve
    :type name: str
    :param label: name of vehicle type or battery for the warning
    :type label: str
    :raises ValueError: if both or (for charging_curve) none are given, or C-rate without capacity
    :return: curve points [[SoC, C-rate]] (None: discharge curve not given)
    :rtype: list
    """
    c_rate_points = obj.get(f"{name}_c_rate")
    points = obj.get(name)
    if c_rate_points is not None and points is not None:
        raise ValueError(f"{label or ''}: give either {name} or {name}_c_rate, not both")
    if c_rate_points is not None:
        if capacity is None:
            raise ValueError(f"{label or ''}: {name}_c_rate needs a capacity")
        return c_rate_points
    if points is None:
        if name == "charging_curve":
            raise ValueError(f"{label or ''}: charging_curve or charging_curve_c_rate missing")
        return None
    # absolute curve (kW) at given capacity
    c_rate_points = [[soc, power / capacity] for soc, power in points]
    # FutureWarning: shown to end users by default (DeprecationWarning is not)
    converted = ", ".join(f"[{soc:g}, {c:g}]" for soc, c in c_rate_points)
    warnings.warn(
        f"{label + ': ' if label else ''}{name} (kW) is deprecated and was converted with "
        f"capacity {capacity:g} kWh to {name}_c_rate [{converted}]: power now scales with "
        f"capacity. Use {name}_c_rate instead.", FutureWarning)
    return c_rate_points


class LoadingCurve:
    """ LoadingCurve class

    The loading curve is described by a 2D graph with given known points.
    Values between known points are computed by linear interpolation.

    * x-axis: state of charge [0 - 1]
    * y-axis: possible charging power in kW [0 - ∞ kW]
    """

    def __init__(self, points):
        self.points = []
        self.max_power = 0
        for p in sorted(points, key=lambda a: a[0]):
            assert len(p) == 2, 'len of {} is {}'.format(p, len(p))
            self.points.append((p[0], p[1]))
            self.max_power = max(p[1], self.max_power)
        assert self.points[0][0] == 0.0
        assert self.points[-1][0] == 1

    def power_from_soc(self, soc):
        """ Perform a lookup.

        :param soc: state of charge
        :type soc: numeric
        :return: power
        :rtype: numeric
        """

        # allow soc < 0 for ALLOW_NEGATIVE_SOC option
        assert soc <= 1

        for i, p in enumerate(self.points):
            if p[0] >= soc:
                if i == 0:
                    # first point
                    return p[1]
                else:
                    prev_point = self.points[i - 1]
                    soc_a = prev_point[0]
                    soc_b = p[0]
                    t = (soc - soc_a) / (soc_b - soc_a)
                    pow_a = prev_point[1]
                    pow_b = p[1]

                    # lerp
                    power = pow_a + (pow_b - pow_a) * t
                    return power

    def clamped(self, max_power, pre_scale=1, post_scale=1):
        """ Return a new instance with clamped power.

        :param max_power: power
        :type max_power: numeric
        :param pre_scale: scaling factor applied to all points before clamping
        :type pre_scale: numeric
        :param post_scale: scaling factor applied to all points after clamping
        :type post_scale: numeric
        :return: loating curve
        :rtype: object
        """

        pre_scaled_points = [(p[0], pre_scale*p[1]) for p in self.points]

        new_points = []
        for i, p in enumerate(pre_scaled_points[:-1]):
            next_point = self.points[i + 1]

            soc_a = p[0]
            soc_b = next_point[0]
            pow_a = p[1]
            pow_b = next_point[1]

            if pow_a <= max_power and pow_b <= max_power:
                new_points.append((p[0], p[1]))
            elif pow_a >= max_power and pow_b >= max_power:
                new_points.append((p[0], max_power))
            elif pow_a <= max_power and pow_b >= max_power:
                new_points.append((p[0], p[1]))
                # intersect lines
                t = (max_power - pow_a) / (pow_b - pow_a)
                soc = soc_a + (soc_b - soc_a) * t
                new_points.append((soc, max_power))
            elif pow_a >= max_power and pow_b <= max_power:
                new_points.append((p[0], max_power))
                # intersect lines
                t = (max_power - pow_a) / (pow_b - pow_a)
                soc = soc_a + (soc_b - soc_a) * t
                new_points.append((soc, max_power))
        else:
            # append last point
            new_points.append((1.0, min(max_power, next_point[1])))

        post_scaled = [(p[0], post_scale*p[1]) for p in new_points]

        return LoadingCurve(post_scaled)

    def scaled(self, factor):
        """ Return a new instance with all powers multiplied by factor.

        :param factor: scaling factor
        :type factor: numeric
        :return: loading curve
        :rtype: spice_ev.loading_curve.LoadingCurve
        """
        return LoadingCurve([(soc, power * factor) for soc, power in self.points])

    def get_section_boundary(self, soc):
        """ Find linear section where given SOC value is located.

        :param soc: Find the section that contains this SOC.
        :type soc: numeric
        :return: Indicies of start and end points of linear section containing abovementioned SOC.
                 First section if soc < 0, last section if soc > 1.
        :rtype: (int, int)
        """

        idx_1 = 0
        while idx_1 < len(self.points) - 1:
            idx_2 = idx_1 + 1
            x2 = self.points[idx_2][0]
            if soc >= x2:
                idx_1 += 1
            else:
                break

        return idx_1, idx_2

    def __str__(self):
        return 'LoadingCurve {}'.format(vars(self))
