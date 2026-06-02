import serial
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.animation as animation
from collections import deque
import threading
import time
import os

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
PORT       = 'COM3'
BAUD       = 115200
FS         = 100        # Hz — must match STM32
DURATION_S = 30         # auto-stop after this many seconds

# --- Data fusion weights (must sum to 1.0) ---
RUBBER_PRIOR = 0.85
TMP61_PRIOR  = 0.15

# --- Rubber sensor thresholds ---
RUBBER_MID        = 2500
RUBBER_HYSTERESIS = 50

# --- TMP61 thresholds ---
TMP61_MID         = 2600
TMP61_HYSTERESIS  = 70

# --- Fusion matching window ---
MATCH_WINDOW = 4.0   # seconds: detections within this are considered the same breath

DISPLAY_WINDOW = FS * DURATION_S

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
lock = threading.Lock()

rubber_samples = deque(maxlen=DISPLAY_WINDOW)
tmp61_samples  = deque(maxlen=DISPLAY_WINDOW)
timestamps     = deque(maxlen=DISPLAY_WINDOW)

rubber_events = []
tmp61_events  = []

rubber_rates = []
tmp61_rates  = []
fused_rates  = []

all_samples = []

stop_event   = threading.Event()
sample_count = 0

# ---------------------------------------------------------------------------
# Per-sensor detection state
# ---------------------------------------------------------------------------
rubber_state   = None
rubber_last_inh = None
tmp61_state    = None
tmp61_last_inh  = None

# ---------------------------------------------------------------------------
# Fusion pending state
# ---------------------------------------------------------------------------
rubber_pending = None
tmp61_pending  = None

# ---------------------------------------------------------------------------
# Breath detection
# ---------------------------------------------------------------------------
def _detect(adc, t_sec, mid, hyst, state_ref, last_inh_ref,
            events_list, rates_list, label, invert=False):
    """
    One complete breath = inhale -> exhale (in that order).

    State machine:
      None     : waiting for first inhale
      'inhale' : inhale seen, waiting for exhale to complete the cycle
      'exhale' : cycle complete, waiting for next inhale

    Lone exhale at recording start  -> ignored (no prior inhale)
    Lone inhale at recording end    -> ignored (no following exhale)
    """
    state, last_inh = state_ref, last_inh_ref

    if invert:
        inhale_cond = adc < (mid - hyst)
        exhale_cond = adc > (mid + hyst)
    else:
        inhale_cond = adc > (mid + hyst)
        exhale_cond = adc < (mid - hyst)

    if state != 'inhale' and inhale_cond:
        # Mark inhale start time
        state    = 'inhale'
        last_inh = t_sec
        events_list.append((t_sec, 'inhale'))

    elif state == 'inhale' and exhale_cond:
        # Exhale completing a valid inhale->exhale cycle
        cycle = t_sec - last_inh
        if 1.0 < cycle < 15.0:
            bpm = 60.0 / cycle
            rates_list.append({'Time_s': t_sec, 'BPM': bpm,
                               'CycleDuration_s': cycle})
            print(f"  [{label}] t={t_sec:.1f}s  {bpm:.1f} BPM  (cycle={cycle:.1f}s)")
        state = 'exhale'
        events_list.append((t_sec, 'exhale'))

    # exhale when state is None/'exhale' -> ignored (no preceding inhale)

    return state, last_inh

# ---------------------------------------------------------------------------
# Data fusion
# ---------------------------------------------------------------------------
def _compute_fused_bpm(bpm_r, bpm_t):
    """Weighted average. Rubber dominates; TMP61 weight drops above 20 BPM."""
    if bpm_r > 20:
        w_r, w_t = 0.97, 0.03
    else:
        w_r, w_t = RUBBER_PRIOR, TMP61_PRIOR
    return w_r * bpm_r + w_t * bpm_t


def _fuse_bpm(t_sec, source):
    """
    Called when a new breath cycle is detected by one sensor.

    Priority rules (rubber dominates):
      1. Rubber detects → immediately check if TMP61 already matched nearby.
         - Yes  → fuse weighted BPM (both sensors)
         - No   → commit as rubber-only immediately (don't wait for TMP61)
           Any stale TMP61 pending older than MATCH_WINDOW is discarded.
      2. TMP61 detects → only useful if rubber already has a pending match.
         - Rubber pending and within MATCH_WINDOW → fuse (both sensors)
         - No rubber pending → discard (TMP61-only not trusted)
    """
    global rubber_pending, tmp61_pending

    r_vals = [r['BPM'] for r in rubber_rates[-3:]]
    t_vals = [r['BPM'] for r in tmp61_rates[-3:]]

    if source == 'rubber':
        # First: expire any stale rubber_pending that was never matched
        # (shouldn't happen since rubber commits immediately, but just in case)
        rubber_pending = t_sec

        if tmp61_pending is not None and abs(t_sec - tmp61_pending) <= MATCH_WINDOW:
            # TMP61 had a recent detection — fuse both
            if r_vals and t_vals:
                bpm_fused = _compute_fused_bpm(r_vals[-1], t_vals[-1])
                fused_rates.append({'Time_s': t_sec, 'BPM': bpm_fused, 'Source': 'both'})
                print(f"  [FUSED-both]        t={t_sec:.1f}s  {bpm_fused:.1f} BPM")
            tmp61_pending  = None
            rubber_pending = None
        else:
            # No TMP61 match — commit rubber-only immediately
            # Rubber is trusted enough to stand alone
            if r_vals:
                fused_rates.append({'Time_s': t_sec, 'BPM': r_vals[-1], 'Source': 'rubber_only'})
                print(f"  [FUSED-rubber_only] t={t_sec:.1f}s  {r_vals[-1]:.1f} BPM")
            tmp61_pending  = None   # discard any expired TMP61 pending
            rubber_pending = None

    elif source == 'tmp61':
        # TMP61 only contributes if rubber already has a pending match
        if rubber_pending is not None and abs(t_sec - rubber_pending) <= MATCH_WINDOW:
            # Rubber was waiting — fuse both
            if r_vals and t_vals:
                bpm_fused = _compute_fused_bpm(r_vals[-1], t_vals[-1])
                fused_rates.append({'Time_s': t_sec, 'BPM': bpm_fused, 'Source': 'both'})
                print(f"  [FUSED-both]        t={t_sec:.1f}s  {bpm_fused:.1f} BPM")
            rubber_pending = None
            tmp61_pending  = None
        else:
            # No rubber pending — TMP61-only, discard
            tmp61_pending = t_sec   # store in case rubber arrives soon after
            print(f"  [TMP61-pending]     t={t_sec:.1f}s  (waiting for rubber...)")


def _flush_pending_fused(t_sec):
    """
    End-of-recording cleanup.
    Any unmatched rubber detection → counts as rubber-only fused entry.
    Any unmatched TMP61 detection  → discarded.
    """
    global rubber_pending, tmp61_pending

    if rubber_pending is not None:
        r_vals = [r['BPM'] for r in rubber_rates[-3:]]
        if r_vals:
            fused_rates.append({'Time_s': rubber_pending,
                                'BPM': r_vals[-1],
                                'Source': 'rubber_only'})
            print(f"  [FUSED-rubber_only] t={rubber_pending:.1f}s  {r_vals[-1]:.1f} BPM")
        rubber_pending = None

    tmp61_pending = None   # discard silently

# ---------------------------------------------------------------------------
# Serial reader thread
# ---------------------------------------------------------------------------
def serial_reader():
    global sample_count, rubber_state, rubber_last_inh, tmp61_state, tmp61_last_inh

    ser = serial.Serial(port=PORT, baudrate=BAUD, timeout=1)
    print(f"Raw ADC: {ser}")
    time.sleep(1)
    ser.reset_input_buffer()
    print(f"Connected to {PORT}. Recording for {DURATION_S}s...\n")

    start_time = time.time()
    last_t_sec = 0.0

    try:
        while not stop_event.is_set():
            if (time.time() - start_time) >= DURATION_S:
                print(f"\n{DURATION_S}s reached — stopping capture.")
                stop_event.set()
                break

            while ser.in_waiting:
                raw = ser.readline().decode('utf-8', errors='ignore').strip()
                if not raw:
                    continue

                parts = raw.split(',')
                if len(parts) != 2:
                    continue
                try:
                    adc_r = int(parts[0])
                    adc_t = int(parts[1])
                except ValueError:
                    continue

                t_sec = sample_count / FS
                last_t_sec = t_sec
                sample_count += 1

                with lock:
                    rubber_samples.append(adc_r)
                    tmp61_samples.append(adc_t)
                    timestamps.append(t_sec)
                    all_samples.append({'Time_s': t_sec, 'Rubber': adc_r, 'TMP61': adc_t})

                    # Record list lengths before detection
                    prev_rubber_len = len(rubber_rates)
                    prev_tmp61_len  = len(tmp61_rates)

                    # Run detection for each sensor independently
                    rubber_state, rubber_last_inh = _detect(
                        adc_r, t_sec,
                        RUBBER_MID, RUBBER_HYSTERESIS,
                        rubber_state, rubber_last_inh,
                        rubber_events, rubber_rates, 'Rubber'
                    )
                    tmp61_state, tmp61_last_inh = _detect(
                        adc_t, t_sec,
                        TMP61_MID, TMP61_HYSTERESIS,
                        tmp61_state, tmp61_last_inh,
                        tmp61_events, tmp61_rates, 'TMP61',
                        invert=True
                    )

                    # Only fuse when a NEW cycle was just detected
                    if len(rubber_rates) > prev_rubber_len:
                        _fuse_bpm(t_sec, source='rubber')
                    if len(tmp61_rates) > prev_tmp61_len:
                        _fuse_bpm(t_sec, source='tmp61')

    finally:
        _flush_pending_fused(last_t_sec)
        ser.close()

# ---------------------------------------------------------------------------
# Save results
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Save results
# ---------------------------------------------------------------------------
def _save_data():
    save_dir = os.path.dirname(os.path.abspath(__file__))

    # --- CSV exports (unchanged) ---
    if all_samples:
        df = pd.DataFrame(all_samples)
        p  = os.path.join(save_dir, "breath_raw_dual.csv")
        df.to_csv(p, index=False)
        print(f"Raw samples    -> {p}")

    for label, rates in [('rubber', rubber_rates), ('tmp61', tmp61_rates)]:
        if rates:
            df = pd.DataFrame(rates)
            p  = os.path.join(save_dir, f"breath_rates_{label}.csv")
            df.to_csv(p, index=False)
            print(f"{label} BPM rates -> {p}")

    if fused_rates:
        df = pd.DataFrame(fused_rates)
        p  = os.path.join(save_dir, "breath_rates_fused.csv")
        df.to_csv(p, index=False)
        print(f"Fused BPM      -> {p}")

    # --- Excel export (all sheets in one file) ---
    xlsx_path = os.path.join(save_dir, "breath_data.xlsx")
    with pd.ExcelWriter(xlsx_path, engine='openpyxl') as writer:

        # Sheet 1: Raw time-series (Rubber + TMP61 ADC)
        if all_samples:
            df_raw = pd.DataFrame(all_samples)
            df_raw.columns = ['Time_s', 'Rubber_ADC', 'TMP61_ADC']
            df_raw.to_excel(writer, sheet_name='Raw Time Series', index=False)

            # Auto-width columns
            ws = writer.sheets['Raw Time Series']
            for col in ws.columns:
                max_len = max(len(str(cell.value)) for cell in col if cell.value)
                ws.column_dimensions[col[0].column_letter].width = max_len + 4

        # Sheet 2: Rubber BPM
        if rubber_rates:
            df_r = pd.DataFrame(rubber_rates)
            df_r.to_excel(writer, sheet_name='Rubber BPM', index=False)
            ws = writer.sheets['Rubber BPM']
            for col in ws.columns:
                max_len = max(len(str(cell.value)) for cell in col if cell.value)
                ws.column_dimensions[col[0].column_letter].width = max_len + 4

        # Sheet 3: TMP61 BPM
        if tmp61_rates:
            df_t = pd.DataFrame(tmp61_rates)
            df_t.to_excel(writer, sheet_name='TMP61 BPM', index=False)
            ws = writer.sheets['TMP61 BPM']
            for col in ws.columns:
                max_len = max(len(str(cell.value)) for cell in col if cell.value)
                ws.column_dimensions[col[0].column_letter].width = max_len + 4

        # Sheet 4: Fused BPM
        if fused_rates:
            df_f = pd.DataFrame(fused_rates)
            df_f.to_excel(writer, sheet_name='Fused BPM', index=False)
            ws = writer.sheets['Fused BPM']
            for col in ws.columns:
                max_len = max(len(str(cell.value)) for cell in col if cell.value)
                ws.column_dimensions[col[0].column_letter].width = max_len + 4

    print(f"Excel workbook -> {xlsx_path}")

    # --- Summary printout (unchanged) ---
    print(f"\n--- Summary ({DURATION_S}s) ---")
    for label, rates in [('Rubber', rubber_rates), ('TMP61', tmp61_rates), ('Fused', fused_rates)]:
        if rates:
            bpms = [r['BPM'] for r in rates]
            print(f"{label:8s}: {len(bpms)} cycles | "
                  f"Mean={np.mean(bpms):.1f} | Std={np.std(bpms):.1f} | "
                  f"Min={np.min(bpms):.1f} | Max={np.max(bpms):.1f} BPM")
        else:
            print(f"{label:8s}: No cycles detected.")

# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
print("=" * 50)
print("  Dual-Sensor Breath Rate Monitor — Ready")
print("=" * 50)
input("\n  Press ENTER when you are ready to start...\n")
print("  GO! Begin breathing with the metronome.\n")

thread = threading.Thread(target=serial_reader, daemon=True)
thread.start()

# ---------------------------------------------------------------------------
# Plot setup
# ---------------------------------------------------------------------------
fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(13, 9))
fig.suptitle("Dual-Sensor Breath Rate Monitor — Live", fontsize=13)

line_rubber, = ax1.plot([], [], color='steelblue', linewidth=1, label='Rubber ADC')
ax1.axhline(RUBBER_MID + RUBBER_HYSTERESIS, color='dodgerblue', linestyle=':', linewidth=0.8)
ax1.axhline(RUBBER_MID - RUBBER_HYSTERESIS, color='tomato',     linestyle=':', linewidth=0.8)
rub_inh = ax1.scatter([], [], color='dodgerblue', zorder=5, s=35, label='Inhale')
rub_exh = ax1.scatter([], [], color='tomato',     zorder=5, s=35, label='Exhale')
ax1.set_ylabel("Rubber ADC")
ax1.set_xlim(0, DURATION_S)
ax1.set_ylim(500, 4000)
ax1.legend(loc='upper right', fontsize=7, ncol=3)
ax1.grid(True, alpha=0.3)

line_tmp61, = ax2.plot([], [], color='darkorange', linewidth=1, label='TMP61 ADC')
ax2.axhline(TMP61_MID + TMP61_HYSTERESIS, color='dodgerblue', linestyle=':', linewidth=0.8)
ax2.axhline(TMP61_MID - TMP61_HYSTERESIS, color='tomato',     linestyle=':', linewidth=0.8)
tmp_inh = ax2.scatter([], [], color='dodgerblue', zorder=5, s=35, label='Inhale')
tmp_exh = ax2.scatter([], [], color='tomato',     zorder=5, s=35, label='Exhale')
ax2.set_ylabel("TMP61 ADC")
ax2.set_xlim(0, DURATION_S)
ax2.set_ylim(500, 4000)
ax2.legend(loc='upper right', fontsize=7, ncol=3)
ax2.grid(True, alpha=0.3)

line_bpm_r, = ax3.plot([], [], 'o-', color='steelblue',      linewidth=1.5, markersize=4, label='Rubber BPM')
line_bpm_t, = ax3.plot([], [], 's-', color='darkorange',     linewidth=1.5, markersize=4, label='TMP61 BPM')
line_bpm_f, = ax3.plot([], [], 'D-', color='mediumseagreen', linewidth=2,   markersize=5, label='Fused BPM')
ax3.set_ylabel("Breath Rate (BPM)")
ax3.set_xlabel("Time (s)")
ax3.set_xlim(0, DURATION_S)
ax3.set_ylim(0, 40)
ax3.legend(loc='upper right', fontsize=7, ncol=3)
ax3.grid(True, alpha=0.3)

# ---------------------------------------------------------------------------
# Animation
# ---------------------------------------------------------------------------
def update(frame):
    with lock:
        ts   = list(timestamps)
        rs   = list(rubber_samples)
        ts61 = list(tmp61_samples)
        r_ev = list(rubber_events)
        t_ev = list(tmp61_events)
        r_br = list(rubber_rates)
        t_br = list(tmp61_rates)
        f_br = list(fused_rates)

    if not ts:
        return

    elapsed = ts[-1]

    # Rubber signal
    line_rubber.set_data(ts, rs)
    ax1.set_xlabel(f"Elapsed: {elapsed:.1f}s / {DURATION_S}s", fontsize=8)
    r_inh_pts = [(t, RUBBER_MID + RUBBER_HYSTERESIS) for t, k in r_ev if k == 'inhale']
    r_exh_pts = [(t, RUBBER_MID - RUBBER_HYSTERESIS) for t, k in r_ev if k == 'exhale']
    rub_inh.set_offsets(np.array(r_inh_pts) if r_inh_pts else np.empty((0, 2)))
    rub_exh.set_offsets(np.array(r_exh_pts) if r_exh_pts else np.empty((0, 2)))

    # TMP61 signal
    line_tmp61.set_data(ts, ts61)
    t_inh_pts = [(t, TMP61_MID + TMP61_HYSTERESIS) for t, k in t_ev if k == 'inhale']
    t_exh_pts = [(t, TMP61_MID - TMP61_HYSTERESIS) for t, k in t_ev if k == 'exhale']
    tmp_inh.set_offsets(np.array(t_inh_pts) if t_inh_pts else np.empty((0, 2)))
    tmp_exh.set_offsets(np.array(t_exh_pts) if t_exh_pts else np.empty((0, 2)))

    # BPM traces
    if r_br:
        line_bpm_r.set_data([x['Time_s'] for x in r_br], [x['BPM'] for x in r_br])
    if t_br:
        line_bpm_t.set_data([x['Time_s'] for x in t_br], [x['BPM'] for x in t_br])
    if f_br:
        line_bpm_f.set_data([x['Time_s'] for x in f_br], [x['BPM'] for x in f_br])
        ax3.set_title(f"Fused (latest): {f_br[-1]['BPM']:.1f} BPM  |  Source: {f_br[-1]['Source']}", fontsize=10)

    if stop_event.is_set():
        ani.event_source.stop()
        plt.savefig("breath_result_dual.png", dpi=150, bbox_inches='tight')
        print("Plot saved: breath_result_dual.png")
        _save_data()


ani = animation.FuncAnimation(fig, update, interval=30, blit=False, cache_frame_data=False)

try:
    plt.tight_layout()
    plt.show()
except KeyboardInterrupt:
    stop_event.set()
    _save_data()