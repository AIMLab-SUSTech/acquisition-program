import numpy as np


def generate_flyscan(
    vx=20.0, vy=5.0, ax=200.0, ay=100.0,
    dx=12.0, dy=0.5, rows=5, dt=0.0001,
):
    if min(vx, vy, ax, ay, dx, dy, dt) <= 0:
        raise ValueError("运动参数必须大于0")
    rows = int(rows)
    if rows < 2:
        raise ValueError("rows >= 2")

    if dy <= vy ** 2 / ay:
        Ty = 2 * np.sqrt(dy / ay)
    else:
        Ty = dy / vy + vy / ay

    Vx = min(vx, np.sqrt(ax * dx))

    def required_distance(v):
        T = max(v / ax, Ty)
        return v ** 2 / (2 * ax) + v * T / 2

    if required_distance(Vx) > dx:
        low, high = 0.0, Vx
        for _ in range(60):
            mid = (low + high) / 2
            if required_distance(mid) > dx:
                high = mid
            else:
                low = mid
        Vx = low

    Tx = Vx / ax
    T = max(Tx, Ty)
    d_acc = Vx ** 2 / (2 * ax)
    d_dec = Vx * T / 2
    ax_dec = Vx / T
    tr = (2 * dy / ay) / (T + np.sqrt(max(0, T ** 2 - 4 * dy / ay)))
    Vy = dy / (T - tr)
    ay_actual = Vy / tr

    t_all, x_all, y_all = [], [], []
    vx_all, vy_all, ax_all, ay_all, phase_all = [], [], [], [], []
    clock = 0.0

    def append_segment(duration, func, phase):
        nonlocal clock
        if duration <= 1e-12:
            return
        n = max(2, int(np.ceil(duration / dt)) + 1)
        t = np.linspace(0, duration, n)
        x, y, ux, uy, accx, accy = func(t)
        if t_all:
            t = t[1:]; x = x[1:]; y = y[1:]
            ux = ux[1:]; uy = uy[1:]; accx = accx[1:]; accy = accy[1:]
        t_all.extend(clock + t); x_all.extend(x); y_all.extend(y)
        vx_all.extend(ux); vy_all.extend(uy)
        ax_all.extend(accx); ay_all.extend(accy)
        phase_all.extend(np.full(len(t), phase))
        clock += duration

    def slow_axis_motion(t):
        y = np.zeros_like(t); v = np.zeros_like(t); a = np.zeros_like(t)
        m1 = t < tr; m2 = (t >= tr) & (t < T - tr); m3 = t >= T - tr
        y[m1] = 0.5 * ay_actual * t[m1] ** 2
        v[m1] = ay_actual * t[m1]
        a[m1] = ay_actual
        y[m2] = Vy * (t[m2] - tr / 2)
        v[m2] = Vy; a[m2] = 0
        y[m3] = dy - 0.5 * ay_actual * (T - t[m3]) ** 2
        v[m3] = ay_actual * (T - t[m3]); a[m3] = -ay_actual
        return y, v, a

    for row in range(rows):
        s = 1 if row % 2 == 0 else -1
        x_start = 0 if s == 1 else dx
        x_end = dx if s == 1 else 0
        y_start = row * dy
        last_row = row == rows - 1
        current_d_dec = d_acc if last_row else d_dec
        T_cruise = max(0, (dx - d_acc - current_d_dec) / Vx)

        def acceleration(t, x_start=x_start, y_start=y_start, s=s):
            return (x_start + s * 0.5 * ax * t ** 2,
                    np.full_like(t, y_start), s * ax * t,
                    np.zeros_like(t), np.full_like(t, s * ax),
                    np.zeros_like(t))
        append_segment(Tx, acceleration, 0)

        def cruise(t, x_start=x_start, y_start=y_start, s=s):
            return (x_start + s * (d_acc + Vx * t),
                    np.full_like(t, y_start), np.full_like(t, s * Vx),
                    np.zeros_like(t), np.zeros_like(t), np.zeros_like(t))
        append_segment(T_cruise, cruise, 1)

        if not last_row:
            def transition(t, x_end=x_end, y_start=y_start, s=s):
                y_offset, uy, accy = slow_axis_motion(t)
                x = x_end - s * d_dec + s * (Vx * t - 0.5 * ax_dec * t ** 2)
                ux = s * (Vx - ax_dec * t)
                return (x, y_start + y_offset, ux, uy,
                        np.full_like(t, -s * ax_dec), accy)
            append_segment(T, transition, 2)
        else:
            def final_deceleration(t, x_end=x_end, y_start=y_start, s=s):
                return (x_end - s * d_acc + s * (Vx * t - 0.5 * ax * t ** 2),
                        np.full_like(t, y_start),
                        s * (Vx - ax * t), np.zeros_like(t),
                        np.full_like(t, -s * ax), np.zeros_like(t))
            append_segment(Tx, final_deceleration, 3)

    saving = (rows - 1) * min(Tx, Ty)
    traditional_time = clock + saving
    return {
        "t": np.asarray(t_all), "x": np.asarray(x_all), "y": np.asarray(y_all),
        "vx": np.asarray(vx_all), "vy": np.asarray(vy_all),
        "ax": np.asarray(ax_all), "ay": np.asarray(ay_all),
        "phase": np.asarray(phase_all), "Vx": Vx, "Vy": Vy,
        "Tx": Tx, "Ty": Ty, "T": T, "d_acc": d_acc, "d_dec": d_dec,
        "ax_dec": ax_dec, "ay_actual": ay_actual,
        "total_time": clock, "traditional_time": traditional_time,
        "saving": saving, "dx": dx, "dy": dy, "rows": rows,
    }


if __name__ == "__main__":
    d = generate_flyscan(vx=25, vy=2.5, ax=450, ay=7.5,
                         dx=4.4, dy=0.8, rows=5, dt=0.001)
    print({k: d[k] for k in ("Vx", "Vy", "Tx", "Ty", "T", "total_time",
                             "traditional_time", "saving")})
    print("max vx/vy/ax/ay", np.abs(d["vx"]).max(), np.abs(d["vy"]).max(),
          np.abs(d["ax"]).max(), np.abs(d["ay"]).max())
    print("x range", d["x"].min(), d["x"].max(), "y", d["y"].min(), d["y"].max(),
          "n", len(d["t"]))
