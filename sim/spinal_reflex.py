"""Closed-loop L2-L4 spinal myotatic (patellar) stretch reflex circuit.

Implements a biophysical spinal reflex arc coupled to a MuJoCo knee joint:

  1. Muscle Spindle (Ia Afferent):
     Senses quadriceps stretch (knee flexion beyond rest) and stretch velocity,
     plus transient tendon indentation from the reflex hammer. Modulated by
     fusimotor (gamma) gain from descending supraspinal drive.

  2. Afferent Axonal Conduction (Ring Buffer):
     Propagates Ia spikes to the L2-L4 dorsal horn with ~12 ms baseline delay;
     conduction velocity and safety-factor amplitude degrade under Na_v block
     (Lidocaine, Tetrodotoxin).

  3. L2-L4 Spinal Cord Microcircuit:
     - Presynaptic GABA_A gating on Ia terminals (blocked by PTZ/Picrotoxin ->
       hyperreflexia; enhanced by Diazepam -> hyporeflexia).
     - Monosynaptic glutamatergic synapse onto quadriceps alpha-motor neuron
       (attenuated by Ketamine/Ethanol ionotropic glutamate block).
     - Renshaw cell recurrent glycinergic inhibition onto the alpha-MN
       (blocked by Strychnine -> hyperreflexia & clonus).
     - Ia reciprocal inhibitory interneuron silencing the antagonist hamstring
       alpha-MN via glycine (Sherrington's reciprocal innervation).

  4. Efferent Motor Axon + NMJ + Muscle Twitch Dynamics:
     Propagates alpha-MN firing across a ~12 ms efferent delay to the NMJ
     (modulated by AChE inhibition e.g. Donepezil) and through a 2nd-order
     excitation-contraction twitch filter to produce active knee torque (N*m).

Total healthy loop latency (tap -> quadriceps torque onset): ~30-35 ms.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any
import numpy as np


@dataclass
class ReflexStepTelemetry:
    """Per-step diagnostic state of the L2-L4 spinal reflex loop."""
    ia_rate: float           # Muscle spindle Ia firing (normalized 0..3)
    alpha_ext: float         # Quadriceps alpha-MN firing (0..2)
    alpha_flex: float        # Hamstring alpha-MN firing (0..2)
    renshaw: float           # Renshaw cell inhibitory activity (0..2)
    ia_in: float             # Ia reciprocal inhibitory interneuron (0..2)
    quad_act: float          # Active quadriceps contraction state (0..1.5)
    ham_act: float           # Active hamstring contraction state (0..1.5)
    net_torque_nm: float     # Net torque applied to MuJoCo knee DOF (N*m; <0 = extension)
    loop_delay_ms: float     # Instantaneous afferent + efferent conduction delay (ms)


class SpinalReflexArc:
    """Closed-loop L2-L4 patellar stretch reflex microcircuit."""

    def __init__(
        self,
        dt: float = 0.002,
        base_aff_delay_s: float = 0.012,
        base_eff_delay_s: float = 0.012,
        max_quad_torque_nm: float = 135.0,
        max_ham_torque_nm: float = 75.0,
    ):
        self.dt = float(dt)
        self.base_aff_delay_s = float(base_aff_delay_s)
        self.base_eff_delay_s = float(base_eff_delay_s)
        self.max_quad_torque_nm = float(max_quad_torque_nm)
        self.max_ham_torque_nm = float(max_ham_torque_nm)

        # Ring buffers sized for up to 120 ms conduction delay under severe Na_v slowing
        self._buf_len = max(16, int(0.120 / self.dt) + 2)
        self._aff_buf: deque[float] = deque([0.0] * self._buf_len, maxlen=self._buf_len)
        self._eff_ext_buf: deque[float] = deque([0.0] * self._buf_len, maxlen=self._buf_len)
        self._eff_flex_buf: deque[float] = deque([0.0] * self._buf_len, maxlen=self._buf_len)

        # Neural population states (membrane / firing rate, normalized)
        self.alpha_ext = 0.0
        self.alpha_flex = 0.0
        self.renshaw = 0.0
        self.ia_in = 0.0

        # Second-order muscle activation states (excitation -> contraction)
        self._quad_exc = 0.0
        self.quad_act = 0.0
        self._ham_exc = 0.0
        self.ham_act = 0.0

        # Tendon tap transient (exponentially decaying mechanical indentation on spindle)
        self._tap_pulse = 0.0
        self.rest_angle: float | None = None

    def reset(self, rest_angle: float | None = None):
        """Reset neural states, delay lines, and muscle activation."""
        self._aff_buf = deque([0.0] * self._buf_len, maxlen=self._buf_len)
        self._eff_ext_buf = deque([0.0] * self._buf_len, maxlen=self._buf_len)
        self._eff_flex_buf = deque([0.0] * self._buf_len, maxlen=self._buf_len)
        self.alpha_ext = 0.0
        self.alpha_flex = 0.0
        self.renshaw = 0.0
        self.ia_in = 0.0
        self._quad_exc = 0.0
        self.quad_act = 0.0
        self._ham_exc = 0.0
        self.ham_act = 0.0
        self._tap_pulse = 0.0
        self.rest_angle = rest_angle

    def trigger_tendon_tap(self, strength: float = 1.0):
        """Deliver a clinical reflex-hammer tap to the patellar tendon.

        Indents the tendon briefly (~15 ms decay), producing an acute
        intrafusal stretch transient on quadriceps Ia muscle spindles.
        """
        self._tap_pulse = max(self._tap_pulse, float(strength))

    def step(
        self,
        knee_angle: float,
        knee_vel: float,
        intent: Any,
        sim_params: dict[str, float] | None = None,
    ) -> ReflexStepTelemetry:
        """Advance the L2-L4 reflex arc by one physics step (dt).

        Parameters
        ----------
        knee_angle : float
            Current MuJoCo left_knee qpos (rad; positive = flexion).
        knee_vel : float
            Current MuJoCo left_knee qvel (rad/s; positive = flexing / stretching quads).
        intent : HumanIntent
            Current descending supraspinal state from the Fish1 connectome readout.
        sim_params : dict
            Drug receptor occupancies from drug_engine.drug_modulation().
        """
        sp = sim_params or {}
        dt = self.dt

        if self.rest_angle is None:
            self.rest_angle = float(knee_angle)

        # ---- Pharmacological receptor parameters ----
        nav_phi = float(np.clip(sp.get("nav_phi", 0.0), 0.0, 1.0))
        gaba_block = float(np.clip(sp.get("gaba_a_phi", 0.0), 0.0, 1.0))
        gaba_pam = float(np.clip(sp.get("gaba_a_pam_phi", 0.0), 0.0, 1.0))
        gly_block = float(np.clip(sp.get("glyr_phi", 0.0), 0.0, 1.0))
        glut_block = float(np.clip(sp.get("glut_iontropic_phi", 0.0), 0.0, 1.0))
        cb1_phi = float(np.clip(sp.get("cnr1_phi", 0.0), 0.0, 1.0))
        ache_phi = float(np.clip(sp.get("ache_phi", 0.0), 0.0, 1.0))
        hrh1_phi = float(np.clip(sp.get("hrh1_phi", 0.0), 0.0, 1.0))
        mtnr_phi = float(np.clip(sp.get("mtnr_phi", 0.0), 0.0, 1.0))
        dat_phi = float(np.clip(sp.get("dat_phi", 0.0), 0.0, 1.0))
        adora_phi = float(np.clip(sp.get("adora_phi", 0.0), 0.0, 1.0))

        # Descending supraspinal state from Fish1 connectome readout
        motor_tone = float(np.clip(getattr(intent, "motor_tone", 1.0), 0.05, 1.0))
        coord = float(np.clip(getattr(intent, "coordination", 1.0), 0.0, 1.0))

        # Axonal Na_v conduction availability & safety factor
        # Local anesthetics (Lidocaine) and TTX slow conduction and cause action potential failure.
        nav_avail = float(np.clip(1.0 - 1.15 * nav_phi, 0.02, 1.0))
        conduction_gain = nav_avail ** 1.35

        # Conduction delays lengthen as Na_v channels are blocked (v ~ sqrt(g_Na))
        delay_factor = 1.0 / np.sqrt(max(0.08, nav_avail))
        aff_steps = int(np.clip(round((self.base_aff_delay_s * delay_factor) / dt), 1, self._buf_len - 1))
        eff_steps = int(np.clip(round((self.base_eff_delay_s * delay_factor) / dt), 1, self._buf_len - 1))
        total_delay_ms = (aff_steps + eff_steps) * dt * 1000.0

        # ---- 1. Muscle Spindle Ia Afferent ----
        # Quadriceps stretches when knee flexes (angle > rest_angle or vel > 0).
        stretch_pos = max(0.0, float(knee_angle) - self.rest_angle)
        stretch_vel = max(0.0, float(knee_vel))

        # Decay the hammer's mechanical tendon indentation (~14 ms time constant)
        tap_now = self._tap_pulse
        self._tap_pulse *= float(np.exp(-dt / 0.014))
        if self._tap_pulse < 1e-4:
            self._tap_pulse = 0.0

        # Fusimotor (gamma-MN) sensitivity: facilitated by stimulants/arousal,
        # dampened by sedatives (H1/MT1) and supraspinal tone loss.
        stim_facil = 1.0 + 0.14 * dat_phi + 0.10 * adora_phi
        sed_damp = 1.0 - 0.35 * hrh1_phi - 0.30 * mtnr_phi
        gamma_gain = float(np.clip(motor_tone * stim_facil * sed_damp, 0.10, 1.35))

        # Prochazka-like spindle response: dynamic velocity (above physiological
        # stretch-velocity threshold so passive gravity return does not trigger
        # clonus when Renshaw/GABA inhibition is intact) + static stretch + tap.
        vel_above_thresh = max(0.0, stretch_vel - 0.85)
        ia_raw = gamma_gain * (
            1.80 * tap_now
            + 0.26 * (vel_above_thresh ** 0.70)
            + 0.22 * stretch_pos
        )
        # Sensory axon propagation (attenuated by Na_v blockade)
        ia_outgoing = float(np.clip(ia_raw * conduction_gain, 0.0, 3.0))
        self._aff_buf.append(ia_outgoing)
        ia_at_cord = self._aff_buf[-1 - aff_steps]

        # ---- 2. L2-L4 Spinal Cord Microcircuit ----
        # Presynaptic GABA_A inhibition on Ia terminals:
        #   - PTZ / Picrotoxin block GABA_A -> disinhibited Ia burst (hyperreflexia)
        #   - Diazepam enhances GABA_A -> blunted Ia burst (hyporeflexia)
        #   - THC (CB1) mildly reduces presynaptic release
        presyn_gain = float(np.clip(
            1.0 + 0.65 * gaba_block - 0.55 * gaba_pam - 0.20 * cb1_phi,
            0.20, 1.85,
        ))
        # Monosynaptic Ia -> alpha-MN glutamatergic synapse (AMPA/NMDA)
        glut_gain = float(np.clip(1.0 - 0.72 * glut_block, 0.15, 1.0))
        # Glycinergic inhibition (Renshaw cells + Ia reciprocal interneurons)
        gly_gain = float(np.clip(1.0 - 0.88 * gly_block, 0.08, 1.0))

        # Supraspinal descending facilitation onto spinal motor pool
        desc_drive = float(np.clip(0.85 * motor_tone * stim_facil * sed_damp, 0.08, 1.35))

        # Monosynaptic excitatory drive to quadriceps alpha-MN
        epsp_ext = 1.45 * presyn_gain * glut_gain * ia_at_cord
        # Recurrent inhibition from Renshaw cells (glycinergic)
        ipsp_renshaw = 0.95 * gly_gain * self.renshaw
        # Leaky rate dynamics (tau_alpha = 8 ms, tau_ren = 18 ms, tau_iain = 10 ms)
        alpha_ext_target = max(0.0, (epsp_ext * desc_drive) - ipsp_renshaw)
        # Threshold nonlinearity (alpha-MN recruitment threshold)
        alpha_ext_target = max(0.0, alpha_ext_target - 0.08)
        self.alpha_ext += (dt / 0.008) * (alpha_ext_target - self.alpha_ext)
        self.alpha_ext = float(np.clip(self.alpha_ext, 0.0, 2.2))

        # Renshaw cell driven by alpha-MN axon collaterals (nicotinic cholinergic)
        renshaw_target = 0.95 * self.alpha_ext
        self.renshaw += (dt / 0.018) * (renshaw_target - self.renshaw)
        self.renshaw = float(np.clip(self.renshaw, 0.0, 2.2))

        # Ia reciprocal inhibitory interneuron (silences antagonist hamstrings)
        iain_target = 1.10 * presyn_gain * glut_gain * ia_at_cord
        self.ia_in += (dt / 0.010) * (iain_target - self.ia_in)
        self.ia_in = float(np.clip(self.ia_in, 0.0, 2.2))

        # Antagonist hamstring alpha-MN: responds to knee extension stretch (vel < 0),
        # but is reciprocally inhibited by IaIN via glycine (unless Strychnine blocks GlyR).
        ham_stretch_vel = max(0.0, -float(knee_vel))
        ham_stretch_pos = max(0.0, self.rest_angle - float(knee_angle))
        # Under normal GlyR, IaIN strongly suppresses hamstring during the kick;
        # under Strychnine or low coordination, rebound stretch triggers clonus/co-contraction.
        ham_drive = gamma_gain * conduction_gain * (
            0.35 * (ham_stretch_vel ** 0.65) + 0.45 * ham_stretch_pos
        ) * presyn_gain * glut_gain * desc_drive
        ipsp_recip = 1.25 * gly_gain * self.ia_in * max(0.3, coord)
        alpha_flex_target = max(0.0, ham_drive - ipsp_recip - 0.12)
        self.alpha_flex += (dt / 0.008) * (alpha_flex_target - self.alpha_flex)
        self.alpha_flex = float(np.clip(self.alpha_flex, 0.0, 2.0))

        # ---- 3. Efferent Motor Axon Propagation (Ring Buffer) ----
        eff_ext_out = float(np.clip(self.alpha_ext * conduction_gain, 0.0, 2.2))
        eff_flex_out = float(np.clip(self.alpha_flex * conduction_gain, 0.0, 2.0))
        self._eff_ext_buf.append(eff_ext_out)
        self._eff_flex_buf.append(eff_flex_out)
        nmj_ext = self._eff_ext_buf[-1 - eff_steps]
        nmj_flex = self._eff_flex_buf[-1 - eff_steps]

        # ---- 4. NMJ & 2nd-Order Muscle Twitch Dynamics ----
        # AChE inhibitors (Donepezil) boost & prolong synaptic ACh at the NMJ.
        nmj_gain = 1.0 + 0.30 * ache_phi
        tau_exc = 0.015
        tau_act = 0.025
        tau_deact = 0.065 * (1.0 + 0.35 * ache_phi)

        # Quadriceps excitation -> contraction
        self._quad_exc += (dt / tau_exc) * (nmj_ext * nmj_gain - self._quad_exc)
        tau_q = tau_act if self._quad_exc > self.quad_act else tau_deact
        self.quad_act += (dt / tau_q) * (self._quad_exc - self.quad_act)
        self.quad_act = float(np.clip(self.quad_act, 0.0, 1.5))

        # Hamstring excitation -> contraction
        self._ham_exc += (dt / tau_exc) * (nmj_flex * nmj_gain - self._ham_exc)
        tau_h = tau_act if self._ham_exc > self.ham_act else tau_deact
        self.ham_act += (dt / tau_h) * (self._ham_exc - self.ham_act)
        self.ham_act = float(np.clip(self.ham_act, 0.0, 1.5))

        # Net MuJoCo torque on left_knee DOF:
        #   left_knee axis = (0, 1, 0), positive qpos = flexion, negative = extension.
        #   Therefore quadriceps extension applies NEGATIVE torque; hamstring flexion POSITIVE.
        quad_torque = self.max_quad_torque_nm * self.quad_act
        ham_torque = self.max_ham_torque_nm * self.ham_act
        net_torque_nm = float(ham_torque - quad_torque)

        return ReflexStepTelemetry(
            ia_rate=ia_at_cord,
            alpha_ext=self.alpha_ext,
            alpha_flex=self.alpha_flex,
            renshaw=self.renshaw,
            ia_in=self.ia_in,
            quad_act=self.quad_act,
            ham_act=self.ham_act,
            net_torque_nm=net_torque_nm,
            loop_delay_ms=total_delay_ms,
        )
