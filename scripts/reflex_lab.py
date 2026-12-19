#!/usr/bin/env python3
"""Reflex Lab -- an interactive virtual-hospital mini-game.

The user examines a simulated patient (vehicle or any drug from the
catalog) and runs classic bedside reflex tests against a vehicle control
measured in the same session:

  [1] Patellar tendon tap (L2-L4 quadriceps reflex)   -- closed-loop spinal arc + MuJoCo
  [2] Pupillary light reflex (CN II / III)             -- pharmacology model
  [3] Looming visual threat (startle)                  -- live Fish1 network

Everything shown is produced by the same simulation stack that powers the
research benchmarks (Zebrafish Fish1 connectome rate network -> hindbrain
readout -> L2-L4 spinal reflex arc / biped CPG -> MuJoCo humanoid physics).
Values are model outputs, not clinical measurements; the chart says so explicitly.
"""
import os
import sys
import numpy as np
from dataclasses import replace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sim.human_pipeline import HumanPipelineSim, PHYSICS_DT
from sim.drug_engine import list_products, drug_modulation, format_drug_name
from sim.fish_readout import HumanIntent
from sim.spinal_reflex import SpinalReflexArc

LINE = "-" * 62
SNAP_DIR = os.path.join(ROOT, "results", "reflex_lab")

# Clinical reference bands (healthy adult norms; Winter Ch. 4 / clinical texts)
NORM = {
    "tap_peak_kick_rad": 0.45,     # healthy active knee extension kick (rad)
    "tap_latency_ms": 32.0,        # healthy L2-L4 monosynaptic loop latency (ms)
    "pupil_latency_ms": 250.0,
    "pupil_amplitude_pct": 0.40,
    "startle_latency_ms": 280.0,   # looming escape (tachometric)
}


# ---------------------------------------------------------------- helpers
def _open_visual(path):
    """Opens the rendered exam media in the OS viewer (macOS `open`)."""
    try:
        if sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    print(f"  saved          : {path}")


def _run_patellar_trial(drug, dose, record_gif_name=None):
    """Runs a real closed-loop L2-L4 spinal stretch reflex exam in MuJoCo.

    Posture: Patient is supported in the exam harness with the left thigh
    lifted forward (left_hip_pitch = 0.55 rad) and passive knee PD stiffness
    dropped to 3% (~15 N*m/rad, passive capsule/ligament tone only) so the
    lower leg hangs freely under gravity.

    At t = 0.80 s, a reflex hammer taps the patellar tendon, stretching the
    quadriceps Ia muscle spindles. The closed-loop SpinalReflexArc propagates
    Ia spikes through the afferent delay buffer -> L2-L4 monosynaptic
    glutamatergic synapse (gated by GABA_A presynaptic inhibition and Renshaw
    glycinergic inhibition) -> efferent axon delay -> NMJ/twitch filter ->
    active quadriceps extension torque applied to MuJoCo qfrc_applied.
    """
    p = HumanPipelineSim(drug_name=drug, dose=dose, harness=True)
    b = p.body
    jid = mujoco_name2id(b, "left_knee")
    qadr = b.mj_model.jnt_qposadr[jid]
    dofadr = b.mj_model.jnt_dofadr[jid]
    sim_params = (p.mod or {}).get("sim_params") or {}

    _intent_snapshot(p)   # warm the Fish1 connectome drug state once

    # Drop left_knee passive PD stiffness (kp) AND servo damping (kv) to
    # physiological passive joint-capsule baseline so the shin hangs freely
    # and visibly kicks ONLY when the spinal reflex arc actively fires.
    b.kp_scale = {"left_knee": 0.03}
    b.apply_gain_scales()
    if "act_left_knee" in b.act_map:
        aid = b.act_map["act_left_knee"]
        b.mj_model.actuator_biasprm[aid, 2] *= 0.12

    arc = SpinalReflexArc(dt=PHYSICS_DT)

    renderer = None
    frames = []
    out_path = None
    if record_gif_name is not None:
        import mujoco
        os.makedirs(SNAP_DIR, exist_ok=True)
        out_path = os.path.join(SNAP_DIR, record_gif_name)
        renderer = mujoco.Renderer(b.mj_model, 480, 640)

    dur, settle_t, tap_t = 2.6, 0.65, 0.80
    n = int(dur / PHYSICS_DT)
    times, angles, torques, ia_rates, alpha_exts, renshaws = [], [], [], [], [], []
    intent = HumanIntent(forward_drive=0.0, turn_intent=0.0, cadence=0.0,
                         stride_length=0.0, posture_height=1.0,
                         coordination=1.0, motor_tone=1.0, flee_drive=0.0,
                         freeze=True, mode="stand")

    rest_samples = []
    rest_locked = False
    tap_step = int(round(tap_t / PHYSICS_DT))

    for i in range(n):
        t = i * PHYSICS_DT
        if i % 10 == 0:                       # Fish1 descending tone at 50 Hz
            p.neural.step()
            intent = replace(
                _intent_now(p), mode="stand", freeze=True,
                forward_drive=0.0)
        pl, pr = p.cpg.step(PHYSICS_DT, intent)
        targets = p.kin.compute_joint_targets(PHYSICS_DT, pl, pr, intent)
        # Seated/suspended bedside exam pose: left thigh lifted so shin hangs free
        targets["left_hip_pitch"] = 0.55
        targets["left_knee"] = 0.70

        knee_angle = float(b.mj_data.qpos[qadr])
        knee_vel = float(b.mj_data.qvel[dofadr])

        if settle_t <= t < tap_t:
            rest_samples.append(knee_angle)
        elif not rest_locked and t >= tap_t:
            rest_angle = float(np.mean(rest_samples)) if rest_samples else knee_angle
            arc.reset(rest_angle=rest_angle)
            rest_locked = True

        # Reflex hammer tap at t = tap_t: brief mechanical tendon indentation
        if i == tap_step:
            arc.trigger_tendon_tap(strength=1.0)
            b.mj_data.qvel[dofadr] += 0.35

        # Closed-loop L2-L4 spinal reflex step (active after settling)
        if rest_locked and not b.actuators_released:
            tel = arc.step(knee_angle, knee_vel, intent, sim_params)
            b.mj_data.qfrc_applied[dofadr] = tel.net_torque_nm
            torques.append(tel.net_torque_nm)
            ia_rates.append(tel.ia_rate)
            alpha_exts.append(tel.alpha_ext)
            renshaws.append(tel.renshaw)
        else:
            b.mj_data.qfrc_applied[dofadr] = 0.0
            torques.append(0.0)
            ia_rates.append(0.0)
            alpha_exts.append(0.0)
            renshaws.append(0.0)

        b.step(targets)
        times.append(t)
        angles.append(float(b.mj_data.qpos[qadr]))

        if renderer is not None and i % 6 == 0:
            renderer.update_scene(b.mj_data, camera="trackcam")
            frames.append(renderer.render())

    b.mj_data.qfrc_applied[dofadr] = 0.0
    if renderer is not None:
        import imageio
        imageio.mimsave(out_path, frames, fps=12, loop=0)
        renderer.close()

    # ---- Analyze reflex response (post-tap) ----
    pre_angle = float(np.mean(rest_samples)) if rest_samples else angles[tap_step]
    post_angles = angles[tap_step:]
    post_t = times[tap_step:]
    post_torques = torques[tap_step:]
    post_ia = ia_rates[tap_step:]
    post_alpha = alpha_exts[tap_step:]

    # Active quadriceps kick = knee EXTENSION = decrease in flexion angle (pre - angle > 0)
    kicks = [pre_angle - a for a in post_angles]
    peak_kick = max(kicks) if kicks else 0.0

    # Neural onset latency: time from hammer tap until active extensor torque < -2.0 N*m
    onset_latency_ms = None
    for tt, trq in zip(post_t, post_torques):
        if trq < -2.0:
            onset_latency_ms = (tt - post_t[0]) * 1000.0
            break

    # Time to peak extension kick
    t_peak_ms = None
    if peak_kick > 0.03:
        i_pk = int(np.argmax(kicks))
        t_peak_ms = (post_t[i_pk] - post_t[0]) * 1000.0

    # Clonus detection: count distinct secondary extensor torque bursts
    # occurring after the initial reflex twitch has subsided (>150 ms post-tap).
    clonus_beats = 0
    in_burst = False
    burst_count = 0
    for trq in post_torques:
        if trq < -18.0 and not in_burst:
            in_burst = True
            burst_count += 1
        elif trq > -6.0 and in_burst:
            in_burst = False
    clonus_beats = max(0, burst_count - 1)

    return {
        "peak_kick": peak_kick,
        "latency_ms": onset_latency_ms,
        "t_peak_ms": t_peak_ms,
        "peak_torque_nm": abs(min(post_torques)) if post_torques else 0.0,
        "peak_ia": max(post_ia) if post_ia else 0.0,
        "peak_alpha": max(post_alpha) if post_alpha else 0.0,
        "clonus_beats": clonus_beats,
        "trace": kicks[::12],
        "released": b.actuators_released,
        "gif_path": out_path,
    }


def _knee_tap(drug, dose):
    """Runs the closed-loop L2-L4 patellar reflex exam (headless)."""
    return _run_patellar_trial(drug, dose, record_gif_name=None)


def _ask(prompt, default=None):
    try:
        raw = input(prompt).strip()
    except EOFError:
        return None
    return raw if raw else default


def _spark(vals, width=40):
    """ASCII trend of a scalar series."""
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1e-9
    ticks = " .'\"^~*oxOX#"
    idx = [min(len(ticks) - 1, int(abs(v - lo) / rng * (len(ticks) - 1))) for v in vals]
    return "|".join(ticks[i] for i in idx)


def _select_patient():
    """Menu: vehicle or any catalog drug. Returns (drug_name, dose)."""
    print(f"\n{LINE}\n CHECK-IN: choose a patient\n{LINE}")
    prods = list_products()
    for i, p in enumerate(prods, 1):
        print(f"  {i:2d}. {format_drug_name(p)}")
    print(f"  {len(prods) + 1:2d}. Vehicle control (no drug)")
    choice = _ask(f"\nPatient [1-{len(prods) + 1}]: ")
    try:
        idx = int(choice)
    except (TypeError, ValueError):
        idx = len(prods) + 1
    drug = None
    if 1 <= idx <= len(prods):
        drug = prods[idx - 1]
        doses = _ask("Dose (normal=1.0, e.g. 0.5 half / 2.0 double) [1.0]: ")
        try:
            dose = max(0.05, float(doses))
        except (TypeError, ValueError):
            dose = 1.0
    else:
        dose = 0.0
    return drug, dose


def _intent_now(pipeline):
    """Capture the drug state's current motor intent (network already warm)."""
    return pipeline.translator.translate(pipeline.neural, pipeline.mod,
                                         pipeline.stim_mgr)


def _intent_snapshot(pipeline):
    """Warm neural net and capture the drug state's motor intent."""
    for _ in range(40):
        pipeline.neural.step()
    return _intent_now(pipeline)


# ------------------------------------------------------- 1. patellar tap
def mujoco_name2id(body, joint):
    import mujoco
    return mujoco.mj_name2id(body.mj_model, mujoco.mjtObj.mjOBJ_JOINT, joint)


def _rate_tap(patient, control):
    """Clinical Deep Tendon Reflex (DTR) grade (0 to 4+) vs vehicle control."""
    if patient["released"] or patient["latency_ms"] is None or patient["peak_kick"] < 0.03:
        return "0  (ABSENT / areflexia -- reflex arc blocked)"
    if control["peak_kick"] <= 0.05:
        return "uninterpretable (control tap failed)"
    ratio = patient["peak_kick"] / control["peak_kick"]
    if patient["clonus_beats"] >= 1 or ratio > 1.45:
        return "4+ (HYPERREFLEXIA WITH CLONUS)"
    if ratio > 1.18:
        return "3+ (BRISK / hyperreflexia)"
    if ratio > 0.72:
        return "2+ (NORMAL)"
    if ratio > 0.15:
        return "1+ (SLUGGISH / hyporeflexia)"
    return "0  (ABSENT / areflexia)"


def run_tap(patient, dose, control):
    gif_name = f"tap_{(patient or 'vehicle').replace(' ', '_')}.gif"
    res = _run_patellar_trial(patient, dose, record_gif_name=gif_name)
    grade = _rate_tap(res, control)
    print(f"\n{LINE}\n PATELLAR TENDON TAP  (L2-L4 closed-loop myotatic reflex)\n{LINE}")
    print(f"  extension kick : {_spark(res['trace'])}")
    print(f"  peak kick      : {res['peak_kick']:.2f} rad"
          f"   (vehicle {control['peak_kick']:.2f} rad)")
    lat_str = "-- (no firing)" if res["latency_ms"] is None else f"{res['latency_ms']:.1f} ms"
    ctrl_lat = "--" if control["latency_ms"] is None else f"{control['latency_ms']:.1f} ms"
    print(f"  loop latency   : {lat_str}   (vehicle {ctrl_lat}, healthy ~{NORM['tap_latency_ms']:.0f} ms)")
    print(f"  spinal circuit : Ia={res['peak_ia']:.2f} -> alpha-MN={res['peak_alpha']:.2f}"
          f" -> quad torque={res['peak_torque_nm']:.1f} N*m")
    if res["clonus_beats"] > 0:
        print(f"  clonus beats   : {res['clonus_beats']} secondary rebound burst(s)")
    if res["gif_path"]:
        _open_visual(res["gif_path"])
    ratio = res["peak_kick"] / max(0.05, control["peak_kick"])
    print(f"  kick ratio     : {ratio:.2f}x vehicle baseline")
    print(f"  DTR grade      : {grade}")
    print("  (real closed-loop Ia -> L2-L4 alpha-MN/Renshaw -> MuJoCo torque)")
    return res, grade


# --------------------------------------------------- 2. pupillary reflex
def run_pupil(drug, dose, intent):
    tone = float(intent.motor_tone)
    coord = float(intent.coordination)
    # Modeled photomotor arc: latency grows with neural state degradation
    # (tone represents descending drive), amplitude with arousal reserve.
    lat = NORM["pupil_latency_ms"] * (1.0 + 1.6 * (1.0 - tone) + 0.6 * (1.0 - coord))
    amp = NORM["pupil_amplitude_pct"] * coord * (0.25 + 0.75 * tone)
    if lat > 2.0 * NORM["pupil_latency_ms"] or amp < 0.05 * NORM["pupil_amplitude_pct"]:
        grade = "ABSENT / fixed pupils"
    elif lat > 1.4 * NORM["pupil_latency_ms"] or amp < 0.6 * NORM["pupil_amplitude_pct"]:
        grade = "SLUGGISH"
    elif lat < 0.8 * NORM["pupil_latency_ms"]:
        grade = "BRISK (pinpoint/dilated per drug chart)"
    else:
        grade = "NORMAL"
    trace = _spark([1.0 - amp * min(1.0, k / 8.0) for k in range(11)])
    print(f"\n{LINE}\n PUPILLARY LIGHT REFLEX  (CN II -> CN III)\n{LINE}")
    print(f"  constriction   : {trace}")
    print(f"  latency        : {lat:.0f} ms   (healthy ~{NORM['pupil_latency_ms']:.0f})")
    print(f"  amplitude      : {amp * 100:.0f}% constriction"
          f"   (healthy ~{NORM['pupil_amplitude_pct'] * 100:.0f}%)")
    print(f"  interpretation : {grade}")
    print(f"  (modeled from the drug's receptor state; no photomotor arc is")
    print(f"   wired into the fish connectome -- disclosed as such)")
    return {"latency_ms": lat, "amplitude": amp}, grade


# ------------------------------------------------------ 3. looming startle
def run_startle(drug, dose):
    p = HumanPipelineSim(drug_name=drug, dose=dose, harness=True)
    m, _ = p.run(duration=3.0, stim_schedule=[(1.0, "predator")],
                 terminate_on="fall")
    resp = [h for h in m.get("stimulus_events", []) if h["event"] == "escape_response"]
    if resp:
        mode = resp[-1].get("mode", "?")
        lat = resp[-1].get("latency")
        lat = None if lat is None else float(lat) * 1000.0
    else:
        lat, mode = None, "none"
    if lat is None:
        grade = "NO STARTLE (frozen or drive arrested)"
    elif lat <= 0.75 * NORM["startle_latency_ms"]:
        grade = "BRISK / exaggerated startle"
    elif lat <= 1.4 * NORM["startle_latency_ms"]:
        grade = "NORMAL"
    else:
        grade = "SLOW / impaired"
    print(f"\n{LINE}\n LOOMING VISUAL THREAT  (retina -> tectum -> Mauthner)\n{LINE}")
    print(f"  escape latency : {'--' if lat is None else f'{lat:.0f} ms'}"
          f"   (healthy ~{NORM['startle_latency_ms']:.0f})")
    print(f"  response mode  : {mode}")
    print(f"  interpretation : {grade}")
    print(f"  (fullFish1 connectome pathway -- genuinely simulated)")
    return {"latency_ms": lat, "mode": mode}, grade


# ------------------------------------------------------------------ game
def _patient_card(drug, dose, intent):
    mod = drug_modulation(drug, dose)
    print(f"\n{LINE}\n PATIENT CARD\n{LINE}")
    print(f"  drug / dose   : {format_drug_name(drug) if drug else 'Vehicle control'}"
          f"  (dose {dose:.2f})", )
    print(f"  motor tone    : {intent.motor_tone:.2f}")
    print(f"  coordination  : {intent.coordination:.2f}")
    print(f"  posture       : {intent.posture_height:.2f}")
    print(f"  mapped systems: {', '.join(sorted((mod.get('fish_mapping') or {}).keys())) or 'none (vehicle-like)'}")


def main():
    print("\n" + "=" * 62)
    print("  WELCOME TO THE VIRTUAL NEURO-REFLEX LAB")
    print("  bedside reflex tests on a simulated patient")
    print("=" * 62)
    print("  [1] patellar tendon tap   [2] pupillary light reflex")
    print("  [3] looming startle       [p] new patient  [q] quit")

    patient, dose = _select_patient()
    control = _knee_tap(None, 0.0)          # session vehicle baseline
    pipeline_intent = None
    results = []
    p = HumanPipelineSim(drug_name=patient, dose=dose, harness=True)

    while True:
        pipeline_intent = _intent_snapshot(p)
        _patient_card(patient, dose, pipeline_intent)
        choice = _ask("\nEXAM [1/2/3/p/q]: ")
        if choice is None or choice.lower() == "q":
            break
        if choice == "p":
            patient, dose = _select_patient()
            control = _knee_tap(None, 0.0)
            p = HumanPipelineSim(drug_name=patient, dose=dose, harness=True)
            continue
        if choice == "1":
            res, grade = run_tap(patient, dose, control)
            results.append(("patellar tap", grade))
        elif choice == "2":
            res, grade = run_pupil(patient, dose, pipeline_intent)
            results.append(("pupil reflex", grade))
        elif choice == "3":
            res, grade = run_startle(patient, dose)
            results.append(("looming startle", grade))
        else:
            print("  choose 1, 2, 3, p or q")

    print(f"\n{LINE}\n DISCHARGE SUMMARY\n{LINE}")
    for k, g in results:
        print(f"  {k:16s} -> {g}")
    print(f"\nAll values are model outputs from the Fish1-driven humanoid")
    print("stack (simulated examination, not a real clinical measurement).")
    print("Goodbye!\n")


if __name__ == "__main__":
    main()
