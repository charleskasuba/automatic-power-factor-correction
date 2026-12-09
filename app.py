"""
POWER FACTOR CORRECTION SYSTEM - Python Backend
Receives data from ESP32 via POST /api/data and serves Web Dashboard
"""

import os
import time
import json
import math
from datetime import datetime
from flask import Flask, jsonify, request, render_template_string
from flask_cors import CORS
from flask_socketio import SocketIO, emit
from collections import deque
import requests
import warnings
warnings.filterwarnings('ignore')

app = Flask(__name__)
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# ============================================
# DATA CLASS FOR POWER FACTOR CORRECTION
# ============================================
class PFCMonitor:
    def __init__(self):
        self.current_data = {
            'voltage': 230.0,
            'current': 0.0,
            'power_factor': 0.0,
            'target_pf': 0.95,
            'real_power': 0.0,
            'apparent_power': 0.0,
            'reactive_power': 0.0,
            'energy_wh': 0.0,
            'energy_kwh': 0.0,
            'relay_state': False,
            'cap1_state': False,
            'cap2_state': False,
            'cap3_state': False,
            'total_capacitance': 0,
            'pf_correction_active': False,
            'load_status': 'NONE',
            'pf_quality': 'POOR',
            'health_status': 'Healthy',
            'tripped': False,
            'initial_pf': 0.0,
            'pf_phase': '',
            'initial_pf_time': '',
            'timestamp': ''
        }
        
        self.data_history = deque(maxlen=100)
        self.alerts = deque(maxlen=50)
        self.recommendations = deque(maxlen=20)
        self.running = True
        self.last_alert_time = {}
        self.last_data_time = time.time()

        # ============================================
        # ANALYTICS & SAVINGS STATE
        # ============================================
        # Configurable tariff / billing settings (editable from the dashboard)
        self.tariff = {
            'currency': 'ZMW',
            'currency_symbol': 'K',
            'energy_rate': 0.15,          # cost per kWh
            'pf_penalty_threshold': 0.90, # utilities penalise below this PF
            'pf_penalty_rate': 0.005,     # penalty fraction per 0.01 below threshold
            'baseline_pf': 0.85,          # assumed uncorrected PF for savings estimate
            'loss_factor': 0.05,          # fraction of energy lost in I2R (for loss savings)
            'demand_window_sec': 900,     # 15-minute rolling demand window
            'grid_freq': 50.0,            # Hz, used for expected capacitor VARs
            'relay_max_ops': 100000,      # relay contact life
        }

        # Cost accumulation
        self._last_energy_kwh = None
        self._last_energy_time = None
        self.energy_cost_total = 0.0
        self.pf_penalty_total = 0.0
        self.savings_total = 0.0
        self._power_sum = 0.0
        self._sample_count = 0

        # Peak demand & load profile
        self._demand_samples = deque()
        self.peak_power_w = 0.0
        self.peak_current_a = 0.0
        self.peak_demand_kw = 0.0
        self.peak_demand_time = ''
        self.current_demand_kw = 0.0
        self.hourly_profile = [{'sum': 0.0, 'count': 0} for _ in range(24)]

        # Capacitor health / relay wear
        self.relay_ops = {'cap1': 0, 'cap2': 0, 'cap3': 0}
        self._last_cap_states = {'cap1': False, 'cap2': False, 'cap3': False}
        self._pending_cap = {}
        self._eff_samples = {'cap1': deque(maxlen=20), 'cap2': deque(maxlen=20), 'cap3': deque(maxlen=20)}

        # Assistant / browser location context
        self.site_location = None

        # ============================================
        # DEVICE CONNECTION & REMOTE CONTROL STATE
        # ============================================
        self.device_id = None
        self.device_last_seen = None
        self.telemetry_count = 0
        self.offline_after_sec = 30
        self.cap_values = {'cap1': 3.0, 'cap2': 6.0, 'cap3': 3.0}
        self.device_config = {
            'target_pf': 0.95,
            'pf_deadband': 0.02,
            'switch_cooldown_ms': 8000,
            'sample_interval_ms': 3000,
            'mode': 'auto',              # auto | manual
            'manual_step': 0,
            'current_critical_a': 10.0,
            'current_warning_a': 6.5,
            'grid_freq': 50.0,
            'cap1_uf': 3.0,
            'cap2_uf': 6.0,
            'cap3_uf': 3.0,
        }
        self.pending_commands = []
        self.command_seq = 0
        self.command_log = deque(maxlen=50)
        self.last_initial_pf = 0.0
        self.initial_pf_time = ''
        
    def update_from_dict(self, d):
        """Process a data dict (from ESP32 POST or other source)"""
        try:
            def pick(*keys, default=0):
                for k in keys:
                    if k in d and d[k] is not None:
                        return d[k]
                return default

            device_id = pick('device_id', 'deviceId', 'Device_ID', default=None)
            if device_id:
                self.device_id = str(device_id)

            voltage = float(pick('voltage', 'voltage_v', 'Voltage', default=230) or 0)
            current = float(pick('current', 'current_a', 'Current', default=0) or 0)
            real_power = float(pick('active_power', 'active_power_w', 'real_power', 'realPower',
                                    'power_w', default=0) or 0)
            reactive_power = float(pick('reactive_power', 'reactive_power_var', 'reactivePower',
                                        'Reactive_Power', default=0) or 0)
            power_factor = float(pick('pf', 'power_factor', 'powerFactor', default=0.82) or 0)

            # Derive reactive power when the meter does not report it
            if (math.isnan(reactive_power) or reactive_power <= 0) and real_power > 0 and 0 < power_factor <= 1:
                reactive_power = real_power * math.tan(math.acos(min(power_factor, 0.999999)))

            def to_bool(v):
                if isinstance(v, bool):
                    return v
                if isinstance(v, str):
                    return v.lower() in ('1', 'true', 'yes', 'on')
                if isinstance(v, (int, float)):
                    return v != 0
                return bool(v)

            # Work out capacitor relay states from whichever schema the device sends
            if any(k in d for k in ('relay1_on', 'relay2_on', 'relay3_on')):
                cap1 = to_bool(pick('relay1_on', default=False))
                cap2 = to_bool(pick('relay2_on', default=False))
                cap3 = to_bool(pick('relay3_on', default=False))
            elif any(k in d for k in ('cap1', 'cap2', 'cap3', 'relay1', 'relay2', 'relay3')):
                cap1 = to_bool(pick('relay1', 'cap1', default=False))
                cap2 = to_bool(pick('relay2', 'cap2', default=False))
                cap3 = to_bool(pick('relay3', 'cap3', default=False))
            else:
                relay_step = pick('relay_status', 'relay_step', default=-1)
                if isinstance(relay_step, int) and 0 <= relay_step <= 6:
                    step_map = {
                        0: (0, 0, 0),
                        1: (0, 1, 0),
                        2: (0, 0, 1),
                        3: (0, 1, 1),
                        4: (1, 0, 0),
                        5: (1, 1, 0),
                        6: (1, 1, 1),
                    }
                    cap1, cap2, cap3 = step_map[relay_step]
                else:
                    cap1 = cap2 = cap3 = False

            cap_vals = self.cap_values
            total_cap = ((cap_vals.get('cap1', 0) if cap1 else 0)
                         + (cap_vals.get('cap2', 0) if cap2 else 0)
                         + (cap_vals.get('cap3', 0) if cap3 else 0))

            # Prefer an explicit total capacitance from the firmware
            reported_cap = pick('capacitor_uf', 'active_cap_uf', default=None)
            if reported_cap is not None:
                try:
                    total_cap = float(reported_cap)
                except (TypeError, ValueError):
                    pass

            # PZEM-004T reports `energy` in kWh; `energy_wh` (if supplied) is in Wh
            if 'energy_wh' in d:
                energy_kwh = float(d.get('energy_wh') or 0) / 1000.0
            else:
                energy_kwh = float(pick('energy', 'energy_kwh', 'Energy', default=0) or 0)
            energy_wh = energy_kwh * 1000.0

            reported_s = pick('apparent_power_va', 'apparent_power', default=None)
            apparent_power = float(reported_s or 0) if reported_s is not None else (
                real_power / power_factor if power_factor > 0 else voltage * current)

            # The PZEM sometimes returns PF = 0/NaN at light loads; derive it from P and S
            if (math.isnan(power_factor) or power_factor <= 0) and apparent_power > 0 and real_power > 0:
                power_factor = max(0.0, min(1.0, real_power / apparent_power))
                if reactive_power <= 0:
                    reactive_power = math.sqrt(max(0.0, apparent_power ** 2 - real_power ** 2))

            # No current -> no load -> PF must be exactly 0.00
            if current <= 0.05:
                real_power = 0.0
                apparent_power = 0.0
                reactive_power = 0.0
                power_factor = 0.0

            tripped = to_bool(pick('tripped', 'trip', default=self.current_data.get('tripped', False)))

            initial_pf_val = pick('initial_pf', 'initialPF',
                                  default=self.current_data.get('initial_pf', 0.0))
            pf_phase_val = pick('pf_phase', 'phase',
                                default=self.current_data.get('pf_phase', ''))

            # Remember the PF at the moment load appears (no-load -> load)
            previous_current = float(self.current_data.get('current', 0) or 0)
            if previous_current <= 0.05 and current > 0.05:
                self.last_initial_pf = power_factor
                self.initial_pf_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            # Track device connectivity
            self.device_last_seen = time.time()
            self.telemetry_count += 1

            self.current_data['device_id'] = self.device_id
            self.current_data['target_pf'] = self.device_config['target_pf']
            self.current_data['initial_pf'] = float(initial_pf_val or self.last_initial_pf or 0.0)
            self.current_data['pf_phase'] = str(pf_phase_val or '')
            self.current_data['initial_pf_time'] = self.initial_pf_time
            self.current_data['voltage'] = voltage
            self.current_data['current'] = current
            self.current_data['power_factor'] = power_factor
            self.current_data['real_power'] = real_power
            self.current_data['reactive_power'] = reactive_power
            self.current_data['apparent_power'] = apparent_power
            self.current_data['energy_wh'] = energy_wh
            self.current_data['energy_kwh'] = energy_kwh
            self.current_data['cap1_state'] = bool(cap1)
            self.current_data['cap2_state'] = bool(cap2)
            self.current_data['cap3_state'] = bool(cap3)
            self.current_data['total_capacitance'] = total_cap
            self.current_data['relay_state'] = bool(cap1 or cap2 or cap3)
            self.current_data['pf_correction_active'] = bool(cap1 or cap2 or cap3)
            self.current_data['tripped'] = tripped

            if current > 30:
                self.current_data['load_status'] = 'HEAVY'
            elif current > 5:
                self.current_data['load_status'] = 'LIGHT'
            else:
                self.current_data['load_status'] = 'NONE'

            if power_factor >= 0.95:
                self.current_data['pf_quality'] = 'EXCELLENT'
                self.current_data['health_status'] = 'Excellent'
            elif power_factor >= 0.90:
                self.current_data['pf_quality'] = 'GOOD'
                self.current_data['health_status'] = 'Good'
            elif power_factor >= 0.85:
                self.current_data['pf_quality'] = 'ACCEPTABLE'
                self.current_data['health_status'] = 'Monitor'
            else:
                self.current_data['pf_quality'] = 'POOR'
                self.current_data['health_status'] = 'Warning'

            self.current_data['timestamp'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            self._update_analytics(voltage, current, real_power, power_factor, reactive_power,
                                   energy_kwh, cap1, cap2, cap3)
            self.data_history.append(self.current_data.copy())
            self.generate_recommendations()
            self.check_alerts()
            socketio.emit('data_update', self.current_data)
            socketio.emit('analytics_update', self.get_analytics())
            self.last_data_time = time.time()
            return True

        except Exception as e:
            print(f"Process error: {e}")

        return False

    def _update_analytics(self, voltage, current, real_power, pf, reactive_power,
                          energy_kwh, cap1, cap2, cap3):
        """Accumulate cost, demand, load-profile and maintenance analytics."""
        now = time.time()

        # ---- Energy cost & PF penalty ----
        dt = (now - self._last_energy_time) if self._last_energy_time else 0.0
        self._last_energy_time = now

        delta_kwh = 0.0
        if energy_kwh > 0:
            if self._last_energy_kwh is None or energy_kwh < self._last_energy_kwh:
                delta_kwh = 0.0  # first sample or meter reset
            else:
                delta_kwh = energy_kwh - self._last_energy_kwh
            self._last_energy_kwh = energy_kwh
        elif dt > 0:
            # Fallback when the meter does not report cumulative energy
            delta_kwh = real_power * dt / 3600000.0

        cost_delta = delta_kwh * self.tariff['energy_rate']
        self.energy_cost_total += cost_delta

        threshold = self.tariff['pf_penalty_threshold']
        slope = self.tariff['pf_penalty_rate']

        def penalty_fraction(p):
            if p >= threshold:
                return 0.0
            return min(0.5, ((threshold - p) / 0.01) * slope)

        penalty_delta = cost_delta * penalty_fraction(pf)
        self.pf_penalty_total += penalty_delta

        baseline = self.tariff['baseline_pf']
        uncorrected = min(pf, baseline)
        penalty_avoided = max(0.0, cost_delta * (penalty_fraction(uncorrected) - penalty_fraction(pf)))
        loss_savings = 0.0
        if pf > uncorrected and pf > 0:
            loss_savings = cost_delta * self.tariff['loss_factor'] * (1 - (uncorrected / pf) ** 2)
        self.savings_total += penalty_avoided + max(0.0, loss_savings)

        # ---- Peak demand (rolling window) ----
        self._demand_samples.append((now, real_power))
        cutoff = now - self.tariff['demand_window_sec']
        while self._demand_samples and self._demand_samples[0][0] < cutoff:
            self._demand_samples.popleft()
        if self._demand_samples:
            avg_w = sum(p for _, p in self._demand_samples) / len(self._demand_samples)
            self.current_demand_kw = avg_w / 1000.0
            if self.current_demand_kw > self.peak_demand_kw:
                self.peak_demand_kw = self.current_demand_kw
                self.peak_demand_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.peak_power_w = max(self.peak_power_w, real_power)
        self.peak_current_a = max(self.peak_current_a, current)

        # ---- Hourly load profile ----
        hour = datetime.now().hour
        self.hourly_profile[hour]['sum'] += real_power
        self.hourly_profile[hour]['count'] += 1
        self._power_sum += real_power
        self._sample_count += 1

        # ---- Capacitor health & relay wear ----
        caps = {'cap1': bool(cap1), 'cap2': bool(cap2), 'cap3': bool(cap3)}
        caps_uf = self.cap_values
        for key in ('cap1', 'cap2', 'cap3'):
            prev = self._last_cap_states.get(key, False)
            cur = caps[key]
            if cur != prev:
                self.relay_ops[key] += 1
                if cur:
                    self._pending_cap[key] = {'q': reactive_power, 't': now}
                else:
                    self._pending_cap.pop(key, None)

            pending = self._pending_cap.get(key)
            if pending and cur and (now - pending['t']) >= 2.0:
                expected_q = (2.0 * math.pi * self.tariff['grid_freq']
                              * caps_uf[key] * 1e-6 * (voltage ** 2))
                if expected_q > 1.0:
                    actual_drop = pending['q'] - reactive_power
                    ratio = max(0.0, min(1.5, actual_drop / expected_q))
                    self._eff_samples[key].append(ratio)
                self._pending_cap.pop(key, None)

        self._last_cap_states = caps

    def get_analytics(self):
        """Return the current analytics snapshot for the dashboard/API."""
        hourly = []
        for h in range(24):
            bucket = self.hourly_profile[h]
            hourly.append({
                'hour': h,
                'avg_power_w': round(bucket['sum'] / bucket['count'], 1) if bucket['count'] else 0.0,
                'samples': bucket['count'],
            })

        caps_uf = self.cap_values
        labels = {
            'cap1': f"{caps_uf['cap1']:g} uF (Relay 1)",
            'cap2': f"{caps_uf['cap2']:g} uF (Relay 2)",
            'cap3': f"{caps_uf['cap3']:g} uF (Relay 3)",
        }
        max_ops = max(1, int(self.tariff['relay_max_ops']))
        maintenance = []
        for key in ('cap1', 'cap2', 'cap3'):
            ops = self.relay_ops[key]
            wear = min(100.0, ops / max_ops * 100.0)
            samples = self._eff_samples[key]
            effectiveness = (sum(samples) / len(samples)) if samples else 1.0
            effectiveness = max(0.0, min(1.0, effectiveness))
            health = 0.6 * effectiveness * 100.0 + 0.4 * (100.0 - wear)
            health = max(0.0, min(100.0, health))
            if health >= 90:
                status = 'Good'
            elif health >= 75:
                status = 'Monitor'
            elif health >= 50:
                status = 'Service'
            else:
                status = 'Replace'
            maintenance.append({
                'cap': key,
                'label': labels[key],
                'capacitance_uf': caps_uf[key],
                'relay_ops': ops,
                'wear': round(wear, 2),
                'effectiveness': round(effectiveness, 3),
                'health': round(health, 1),
                'status': status,
            })

        avg_power_w = (self._power_sum / self._sample_count) if self._sample_count else 0.0
        monthly_kwh = avg_power_w / 1000.0 * 24.0 * 30.0
        estimated_monthly_cost = monthly_kwh * self.tariff['energy_rate']

        return {
            'currency': self.tariff['currency'],
            'currency_symbol': self.tariff['currency_symbol'],
            'energy_rate': self.tariff['energy_rate'],
            'pf_penalty_threshold': self.tariff['pf_penalty_threshold'],
            'pf_penalty_rate': self.tariff['pf_penalty_rate'],
            'baseline_pf': self.tariff['baseline_pf'],
            'loss_factor': self.tariff['loss_factor'],
            'demand_window_sec': self.tariff['demand_window_sec'],
            'grid_freq': self.tariff['grid_freq'],
            'energy_kwh': round(self.current_data.get('energy_kwh', 0.0), 3),
            'energy_cost_total': round(self.energy_cost_total, 2),
            'pf_penalty_total': round(self.pf_penalty_total, 2),
            'savings_total': round(self.savings_total, 2),
            'estimated_monthly_cost': round(estimated_monthly_cost, 2),
            'avg_power_w': round(avg_power_w, 1),
            'peak_power_w': round(self.peak_power_w, 1),
            'peak_current_a': round(self.peak_current_a, 2),
            'peak_demand_kw': round(self.peak_demand_kw, 3),
            'current_demand_kw': round(self.current_demand_kw, 3),
            'peak_demand_time': self.peak_demand_time,
            'hourly_profile': hourly,
            'maintenance': maintenance,
            'cap_values': {k: float(v) for k, v in self.cap_values.items()},
            'samples': self._sample_count,
        }

    def update_tariff(self, d):
        """Update configurable tariff/billing settings from the dashboard."""
        try:
            if 'currency' in d:
                self.tariff['currency'] = str(d['currency'])[:8]
            if 'currency_symbol' in d:
                self.tariff['currency_symbol'] = str(d['currency_symbol'])[:4]
            if 'energy_rate' in d:
                self.tariff['energy_rate'] = max(0.0, float(d['energy_rate']))
            if 'pf_penalty_threshold' in d:
                self.tariff['pf_penalty_threshold'] = max(0.0, min(1.0, float(d['pf_penalty_threshold'])))
            if 'pf_penalty_rate' in d:
                self.tariff['pf_penalty_rate'] = max(0.0, min(1.0, float(d['pf_penalty_rate'])))
            if 'baseline_pf' in d:
                self.tariff['baseline_pf'] = max(0.0, min(1.0, float(d['baseline_pf'])))
            if 'loss_factor' in d:
                self.tariff['loss_factor'] = max(0.0, min(1.0, float(d['loss_factor'])))
            if 'demand_window_sec' in d:
                self.tariff['demand_window_sec'] = max(60, int(d['demand_window_sec']))
            if 'grid_freq' in d:
                f = float(d['grid_freq'])
                if 40.0 <= f <= 70.0:
                    self.tariff['grid_freq'] = f
            if 'relay_max_ops' in d:
                self.tariff['relay_max_ops'] = max(1, int(d['relay_max_ops']))
            socketio.emit('analytics_update', self.get_analytics())
            return True
        except Exception as e:
            print(f"Tariff update error: {e}")
            return False

    def is_device_online(self):
        return (self.device_last_seen is not None
                and (time.time() - self.device_last_seen) <= self.offline_after_sec)

    def get_device_status(self):
        now = time.time()
        last_seen = None
        seconds = None
        if self.device_last_seen is not None:
            last_seen = datetime.fromtimestamp(self.device_last_seen).strftime('%Y-%m-%d %H:%M:%S')
            seconds = round(now - self.device_last_seen, 1)
        return {
            'device_id': self.device_id or 'unknown',
            'online': self.is_device_online(),
            'last_seen': last_seen or 'never',
            'seconds_since_seen': seconds,
            'offline_after_sec': self.offline_after_sec,
            'telemetry_count': self.telemetry_count,
            'pending_commands': len(self.pending_commands),
            'config': dict(self.device_config),
            'commands': list(self.pending_commands),
        }

    def update_device_config(self, d):
        """Update the firmware configuration (also served to the ESP32)."""
        try:
            cfg = self.device_config
            if 'target_pf' in d:
                cfg['target_pf'] = max(0.5, min(1.0, float(d['target_pf'])))
            if 'pf_deadband' in d:
                cfg['pf_deadband'] = max(0.0, min(0.2, float(d['pf_deadband'])))
            if 'switch_cooldown_ms' in d:
                cfg['switch_cooldown_ms'] = max(0, int(d['switch_cooldown_ms']))
            if 'sample_interval_ms' in d:
                cfg['sample_interval_ms'] = max(500, int(d['sample_interval_ms']))
            if 'mode' in d:
                cfg['mode'] = 'manual' if str(d['mode']).lower() == 'manual' else 'auto'
            if 'manual_step' in d:
                cfg['manual_step'] = max(0, min(5, int(d['manual_step'])))
            if 'current_critical_a' in d:
                cfg['current_critical_a'] = max(0.0, float(d['current_critical_a']))
            if 'current_warning_a' in d:
                cfg['current_warning_a'] = max(0.0, float(d['current_warning_a']))
            if 'grid_freq' in d:
                f = float(d['grid_freq'])
                if 40.0 <= f <= 70.0:
                    cfg['grid_freq'] = f
                    self.tariff['grid_freq'] = f
            if 'cap1_uf' in d:
                cfg['cap1_uf'] = max(0.0, float(d['cap1_uf']))
            if 'cap2_uf' in d:
                cfg['cap2_uf'] = max(0.0, float(d['cap2_uf']))
            if 'cap3_uf' in d:
                cfg['cap3_uf'] = max(0.0, float(d['cap3_uf']))

            self.cap_values = {
                'cap1': cfg['cap1_uf'],
                'cap2': cfg['cap2_uf'],
                'cap3': cfg['cap3_uf'],
            }
            self.current_data['target_pf'] = cfg['target_pf']
            socketio.emit('device_status_update', self.get_device_status())
            socketio.emit('analytics_update', self.get_analytics())
            return True
        except Exception as e:
            print(f"Device config error: {e}")
            return False

    def queue_command(self, command, value=None):
        """Queue a one-shot command for the ESP32 to pick up on its next poll."""
        if not command:
            return None
        self.command_seq += 1
        cmd = {
            'id': self.command_seq,
            'command': str(command),
            'value': value,
            'issued': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        self.pending_commands.append(cmd)
        if len(self.pending_commands) > 20:
            self.pending_commands = self.pending_commands[-20:]
        self.command_log.append(dict(cmd, status='queued'))
        socketio.emit('device_status_update', self.get_device_status())
        return cmd

    def drain_commands(self, device_id=None):
        """Return and clear pending commands (called by the ESP32)."""
        cmds = list(self.pending_commands)
        self.pending_commands = []
        return cmds

    def ack_commands(self, ids):
        acked = set()
        for i in ids or []:
            try:
                acked.add(int(i))
            except (TypeError, ValueError):
                pass
        for entry in self.command_log:
            if entry.get('id') in acked:
                entry['status'] = 'ack'
        socketio.emit('device_status_update', self.get_device_status())

    def _location_summary(self):
        """Human readable description of the browser location, if known."""
        loc = self.site_location
        if not loc:
            return None
        if isinstance(loc, dict):
            parts = []
            if loc.get('place'):
                parts.append(str(loc['place']))
            lat, lon = loc.get('lat'), loc.get('lon')
            if lat is not None and lon is not None:
                parts.append(f"({lat}, {lon})")
            return ', '.join(parts) if parts else None
        return str(loc)

    def _assistant_context(self):
        """Compact live snapshot used by the assistant."""
        d = self.current_data
        a = self.get_analytics()
        return {
            'voltage': d.get('voltage'),
            'current': d.get('current'),
            'power_factor': d.get('power_factor'),
            'pf_quality': d.get('pf_quality'),
            'target_pf': d.get('target_pf'),
            'active_power_w': d.get('real_power'),
            'reactive_power_var': d.get('reactive_power'),
            'load_status': d.get('load_status'),
            'total_capacitance_uf': d.get('total_capacitance'),
            'tripped': d.get('tripped'),
            'energy_kwh': a['energy_kwh'],
            'currency_symbol': a['currency_symbol'],
            'energy_rate': a['energy_rate'],
            'energy_cost_total': a['energy_cost_total'],
            'pf_penalty_total': a['pf_penalty_total'],
            'savings_total': a['savings_total'],
            'estimated_monthly_cost': a['estimated_monthly_cost'],
            'peak_demand_kw': a['peak_demand_kw'],
            'peak_current_a': a['peak_current_a'],
            'current_demand_kw': a['current_demand_kw'],
            'cap_health': [
                {'label': m['label'], 'health': m['health'], 'status': m['status'],
                 'relay_ops': m['relay_ops'], 'wear': m['wear']}
                for m in a['maintenance']
            ],
            'location': self._location_summary(),
        }

    def _llm_reply(self, text):
        """Optional LLM answer when OPENAI_API_KEY is configured."""
        api_key = os.environ.get('OPENAI_API_KEY')
        if not api_key or not text:
            return None
        try:
            system = (
                "You are the AI assistant embedded in an Automatic Power Factor Correction "
                "(APFC) monitoring dashboard for an ESP32 + PZEM-004T + capacitor bank system. "
                "Answer concisely (max ~120 words) using only the live data below. If the user "
                "asks how to improve PF, give practical, safe electrical advice. Never invent "
                "readings. Live data: " + json.dumps(self._assistant_context())
            )
            resp = requests.post(
                'https://api.openai.com/v1/chat/completions',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
                json={
                    'model': os.environ.get('OPENAI_MODEL', 'gpt-4o-mini'),
                    'messages': [
                        {'role': 'system', 'content': system},
                        {'role': 'user', 'content': text},
                    ],
                    'max_tokens': 260,
                    'temperature': 0.4,
                },
                timeout=8,
            )
            if resp.ok:
                return resp.json()['choices'][0]['message']['content'].strip()
        except Exception as e:
            print(f"LLM error: {e}")
        return None

    def assistant_reply(self, message, location=None):
        """Answer a user question about the live system (LLM if configured, else rule-based)."""
        if location:
            self.site_location = location
        text = (message or '').strip()
        q = text.lower()
        if not text:
            return ("Ask me about your power factor, energy cost, savings, peak demand, "
                    "capacitor health, or how to improve PF.")

        llm = self._llm_reply(text)
        if llm:
            return llm

        d = self.current_data
        a = self.get_analytics()
        sym = self.tariff.get('currency_symbol', '')
        pf = float(d.get('power_factor', 0) or 0)
        target = float(d.get('target_pf', 0.95) or 0.95)
        current = float(d.get('current', 0) or 0)
        power = float(d.get('real_power', 0) or 0)
        words = q.split()
        first = words[0] if words else ''

        def has(*needles):
            return any(n in q for n in needles)

        if first in ('hi', 'hello', 'hey', 'yo') and len(words) <= 3:
            return ("Hi! I'm the APFC AI assistant. Ask me about live readings, power factor, "
                    "energy cost and savings, peak demand, or capacitor/relay health.")
        if has('what can you', 'what do you do', 'who are you'):
            return ("I can explain your live readings, energy cost, PF penalties and savings, "
                    "peak demand, relay/capacitor health, and how to improve power factor. "
                    "Try 'What is my power factor?' or 'Which capacitor needs service?'")

        if has('location', 'where am i', 'where is the', 'what city', 'what country', 'gps', 'map'):
            loc = self._location_summary()
            if loc:
                return f"Your browser location is {loc}."
            return ("I don't have a location yet. Allow location access in the browser and "
                    "check the Location card on the dashboard.")

        if has('what is power factor', 'explain power factor', 'meaning of power factor',
               'define power factor') or (has('why') and has('power factor')):
            return ("Power factor (PF) is real power divided by apparent power, from 0 to 1. "
                    "Higher is better; utilities apply a penalty below about 0.90. This system "
                    f"switches capacitor stages to reach the {target:.2f} target.")

        if has('save', 'saving', 'saved', 'money', 'cost', 'bill', 'tariff', 'penalty',
               'price', 'currency', 'pay', 'kwh cost'):
            return (f"Energy used: {a['energy_kwh']:.3f} kWh. Estimated cost {sym}{a['energy_cost_total']:.2f}, "
                    f"PF penalty {sym}{a['pf_penalty_total']:.2f}, savings from correction "
                    f"{sym}{a['savings_total']:.2f}. Projected monthly cost {sym}{a['estimated_monthly_cost']:.2f} "
                    f"at {sym}{a['energy_rate']:.3f}/kWh.")

        if has('peak', 'demand', 'maximum', 'max load', 'highest'):
            return (f"Peak demand is {a['peak_demand_kw']:.3f} kW at {a['peak_demand_time'] or 'n/a'}. "
                    f"Peak current {a['peak_current_a']:.2f} A, peak power {a['peak_power_w']:.1f} W. "
                    f"Current 15-min demand is {a['current_demand_kw']:.3f} kW.")

        if has('capacitor', 'cap ', 'relay', 'maintenance', 'health', 'wear', 'degrad',
               'service', 'replace', 'which cap'):
            lines = [f"- {m['label']}: {m['health']:.0f}% ({m['status']}), "
                     f"{m['relay_ops']} relay ops, wear {m['wear']:.1f}%"
                     for m in a['maintenance']]
            worst = min(a['maintenance'], key=lambda m: m['health'])
            advice = ''
            if worst['status'] in ('Service', 'Replace'):
                advice = f" Priority: {worst['label']} is at {worst['health']:.0f}% ({worst['status']})."
            return "Capacitor bank health:\n" + "\n".join(lines) + advice

        if has('trip', 'overcurrent', 'fault', 'error', 'alarm', 'alert', 'danger'):
            if d.get('tripped'):
                return ("The system is TRIPPED on overcurrent. Capacitors are isolated for safety. "
                        "Reduce the load, then reset the controller.")
            if current > 10:
                return f"Current is {current:.2f} A, near the critical threshold. Watch for a trip."
            return f"No fault detected. Current is {current:.2f} A and the system is normal."

        if has('improve', 'fix', 'increase', 'correct', 'better', 'raise', 'boost'):
            if pf >= target:
                return (f"Your PF is {pf:.3f}, already at/above the {target:.2f} target. Keep "
                        "monitoring and maintain the capacitor bank.")
            return (f"Your PF is {pf:.3f} vs the {target:.2f} target. The controller should connect "
                    "capacitor stages automatically. If PF stays low, check relay operation, capacitor "
                    "health, and whether the bank has enough steps for the load.")

        if has('energy', 'consumption', 'kwh'):
            return f"Energy consumed is {a['energy_kwh']:.3f} kWh."

        if has('voltage', 'volt'):
            return f"Voltage is {d.get('voltage', 0):.1f} V."

        if has('current', 'amp', 'load'):
            return (f"Current is {current:.2f} A with a {d.get('load_status', 'NONE')} load. "
                    f"Active power is {power:.1f} W.")

        if has('pf', 'power factor', 'factor'):
            return (f"Power factor is {pf:.3f} ({d.get('pf_quality', 'UNKNOWN')}) vs target {target:.2f}. "
                    f"Voltage {d.get('voltage', 0):.1f} V, current {current:.2f} A, active power "
                    f"{power:.1f} W, {d.get('total_capacitance', 0)} uF engaged.")

        if has('status', 'overview', 'summary', 'system', 'how is it', 'report'):
            return (f"Voltage {d.get('voltage', 0):.1f} V, current {current:.2f} A, PF {pf:.3f} "
                    f"({d.get('pf_quality', 'UNKNOWN')}), {d.get('total_capacitance', 0)} uF engaged. "
                    f"Peak demand {a['peak_demand_kw']:.3f} kW, estimated savings {sym}{a['savings_total']:.2f}.")

        return ("I can help with live readings, power factor, energy cost/savings, PF penalties, "
                "peak demand, and capacitor/relay health. Try 'What is my power factor?' or "
                "'Which capacitor needs service?'")

    def generate_recommendations(self):
        """Generate recommendations based on PF and load"""
        recommendations = []
        pf = self.current_data.get('power_factor', 0.0)
        current = self.current_data.get('current', 0)
        relay = self.current_data.get('relay_state', False)
        target = self.current_data.get('target_pf', 0.95)
        cap_total = self.current_data.get('total_capacitance', 0)
        
        # No load -> system idle, PF is 0.00; skip PF recommendations
        if current <= 0.05:
            self.recommendations = deque([{
                'type': 'normal',
                'message': 'No load detected - PF is 0.00 while idle',
                'actions': [
                    'Connect a load to begin PF correction',
                    'Capacitor bank is OFF',
                    'System is standing by'
                ],
                'priority': 'LOW'
            }], maxlen=20)
            socketio.emit('recommendations_update', {'recommendations': list(self.recommendations)})
            return
        
        # PF-based recommendations
        if pf < target - 0.10:
            recommendations.append({
                'type': 'critical',
                'message': f'⚠️ VERY LOW POWER FACTOR: {pf:.3f} - Target is {target:.2f}',
                'actions': [
                    'PF correction capacitors should be connected',
                    'Check if relays are functioning properly',
                    f'Need approximately {(target - pf) * 40:.0f}μF more capacitance',
                    'Verify load is inductive (motors, transformers)'
                ],
                'priority': 'HIGH'
            })
        elif pf < target - 0.05:
            recommendations.append({
                'type': 'warning',
                'message': f'📉 Power Factor {pf:.3f} - Below optimal range',
                'actions': [
                    'Monitor PF trend closely',
                    'Consider adding more capacitor stages',
                    'Verify capacitor bank operation',
                    'Check load balancing'
                ],
                'priority': 'MEDIUM'
            })
        elif pf >= target - 0.02:
            recommendations.append({
                'type': 'normal',
                'message': f'✅ EXCELLENT POWER FACTOR: {pf:.3f} - Target achieved!',
                'actions': [
                    'Maintain current operation',
                    'Continue regular monitoring',
                    f'Optimal capacitance: {cap_total:.0f}μF',
                    'Schedule periodic checks'
                ],
                'priority': 'LOW'
            })
        
        # Load-based recommendations
        if current > 40:
            recommendations.append({
                'type': 'warning',
                'message': f'🔴 HIGH LOAD CURRENT: {current:.1f}A',
                'actions': [
                    'Reduce non-critical loads',
                    'Monitor temperature rise',
                    'Check for overload conditions',
                    'Consider load shedding'
                ],
                'priority': 'HIGH'
            })
        elif current > 25:
            recommendations.append({
                'type': 'monitor',
                'message': f'⚠️ ELEVATED LOAD: {current:.1f}A',
                'actions': [
                    'Monitor load trends',
                    'Plan for load distribution',
                    'Check cooling system',
                    'Schedule preventive maintenance'
                ],
                'priority': 'MEDIUM'
            })
        
        # Capacitor status recommendation
        if pf < target - 0.05 and cap_total < 14:
            recommendations.append({
                'type': 'warning',
                'message': f'💡 Insufficient capacitance: {cap_total:.0f}μF connected',
                'actions': [
                    f'Add {(target - pf) * 40:.0f}μF more capacitance',
                    'Check if all capacitors are working',
                    'Consider upgrading capacitor bank',
                    'Verify relay connections'
                ],
                'priority': 'HIGH'
            })
        
        # Energy saving recommendation
        if pf < 0.85 and current > 10:
            loss_percent = (1 - pf) * 100
            recommendations.append({
                'type': 'performance',
                'message': f'💰 Energy loss due to low PF: {loss_percent:.1f}%',
                'actions': [
                    f'Potential savings: Improve PF to save {loss_percent * 0.5:.1f}% on losses',
                    'ROI for capacitor investment: Usually 6-12 months',
                    'Contact electrical contractor for PF correction audit'
                ],
                'priority': 'MEDIUM'
            })
        
        self.recommendations = deque(recommendations, maxlen=20)
        socketio.emit('recommendations_update', {'recommendations': list(self.recommendations)})
    
    def check_alerts(self):
        """Check and generate alerts"""
        alerts = []
        current_time = time.time()
        pf = self.current_data.get('power_factor', 0.0)
        current = self.current_data.get('current', 0)
        target = self.current_data.get('target_pf', 0.95)
        
        # Low PF alert (only when a load is present)
        if current > 0.05 and pf < target - 0.12:
            if 'low_pf' not in self.last_alert_time or current_time - self.last_alert_time['low_pf'] > 120:
                alerts.append({
                    'timestamp': datetime.now().strftime('%H:%M:%S'),
                    'type': 'critical',
                    'message': f'⚠️ CRITICAL LOW POWER FACTOR: {pf:.3f} - Target: {target:.2f} - Immediate correction needed!'
                })
                self.last_alert_time['low_pf'] = current_time
        elif current > 0.05 and pf < target - 0.07:
            if 'low_pf_warning' not in self.last_alert_time or current_time - self.last_alert_time['low_pf_warning'] > 300:
                alerts.append({
                    'timestamp': datetime.now().strftime('%H:%M:%S'),
                    'type': 'warning',
                    'message': f'⚠️ LOW POWER FACTOR: {pf:.3f} - Consider adding more capacitance'
                })
                self.last_alert_time['low_pf_warning'] = current_time
        
        # High current alert
        if current > 45:
            if 'high_current' not in self.last_alert_time or current_time - self.last_alert_time['high_current'] > 60:
                alerts.append({
                    'timestamp': datetime.now().strftime('%H:%M:%S'),
                    'type': 'critical',
                    'message': f'🔴 OVERLOAD: Current {current:.1f}A exceeds safe limit!'
                })
                self.last_alert_time['high_current'] = current_time
        elif current > 35:
            if 'high_current_warning' not in self.last_alert_time or current_time - self.last_alert_time['high_current_warning'] > 300:
                alerts.append({
                    'timestamp': datetime.now().strftime('%H:%M:%S'),
                    'type': 'warning',
                    'message': f'⚠️ HIGH LOAD: Current {current:.1f}A - Monitor closely'
                })
                self.last_alert_time['high_current_warning'] = current_time
        
        # PF achievement alert
        if pf >= target - 0.02 and self.current_data.get('relay_state', False):
            if 'pf_target' not in self.last_alert_time or current_time - self.last_alert_time['pf_target'] > 600:
                alerts.append({
                    'timestamp': datetime.now().strftime('%H:%M:%S'),
                    'type': 'info',
                    'message': f'✅ TARGET POWER FACTOR ACHIEVED: {pf:.3f} - System working optimally!'
                })
                self.last_alert_time['pf_target'] = current_time
        
        for alert in alerts:
            self.alerts.append(alert)
            socketio.emit('new_alert', alert)

# ============================================
# FLASK API ENDPOINTS
# ============================================

monitor = PFCMonitor()

# HTML Dashboard
HTML_TEMPLATE = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Power Factor Correction Monitor</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
    <script src="https://cdn.socket.io/4.5.4/socket.io.min.js"></script>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
    <style>
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }
        
        body {
            font-family: 'Inter', sans-serif;
            background: linear-gradient(135deg, #0f0c29 0%, #302b63 50%, #24243e 100%);
            color: #eee;
            overflow-x: hidden;
        }
        
        ::-webkit-scrollbar {
            width: 8px;
            height: 8px;
        }
        
        ::-webkit-scrollbar-track {
            background: #2a2a3e;
            border-radius: 10px;
        }
        
        ::-webkit-scrollbar-thumb {
            background: #667eea;
            border-radius: 10px;
        }
        
        .header {
            background: rgba(0, 0, 0, 0.8);
            backdrop-filter: blur(10px);
            box-shadow: 0 2px 20px rgba(0,0,0,0.3);
            padding: 1rem 2rem;
            position: sticky;
            top: 0;
            z-index: 1000;
            border-bottom: 1px solid rgba(102, 126, 234, 0.3);
        }
        
        .header-content {
            max-width: 1400px;
            margin: 0 auto;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 1rem;
        }
        
        .logo h1 {
            font-size: 1.5rem;
            font-weight: 700;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }
        
        .logo p {
            font-size: 0.75rem;
            color: #888;
        }
        
        .status-badge {
            display: flex;
            gap: 1rem;
            align-items: center;
        }
        
        .badge {
            padding: 0.5rem 1rem;
            border-radius: 20px;
            font-size: 0.85rem;
            font-weight: 600;
        }
        
        .badge.online {
            background: #10b981;
            color: white;
        }
        
        .badge.warning {
            background: #f59e0b;
            color: black;
        }
        
        .badge.critical {
            background: #ef4444;
            color: white;
        }
        
        .badge.excellent {
            background: #10b981;
            color: white;
        }
        
        .badge.good {
            background: #3b82f6;
            color: white;
        }
        
        .badge.acceptable {
            background: #f59e0b;
            color: black;
        }
        
        .badge.poor {
            background: #ef4444;
            color: white;
        }
        
        .dashboard-container {
            max-width: 1400px;
            margin: 2rem auto;
            padding: 0 2rem;
        }
        
        .pf-card {
            background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
            border-radius: 20px;
            padding: 1.5rem;
            margin-bottom: 2rem;
            border: 1px solid rgba(102, 126, 234, 0.3);
            box-shadow: 0 10px 30px rgba(0,0,0,0.3);
            text-align: center;
        }
        
        .pf-gauge {
            position: relative;
            width: 200px;
            height: 200px;
            margin: 0 auto;
        }
        
        .pf-value {
            position: absolute;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            font-size: 2.5rem;
            font-weight: 800;
            text-align: center;
        }
        
        .pf-label {
            font-size: 0.85rem;
            color: #888;
            margin-top: 0.5rem;
        }
        
        canvas {
            max-width: 100%;
        }
        
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
            gap: 1.5rem;
            margin-bottom: 2rem;
        }
        
        .section-title {
            font-size: 1.2rem;
            font-weight: 700;
            margin-bottom: 1rem;
            display: flex;
            align-items: center;
            gap: 0.5rem;
            color: #ccc;
        }
        
        .section-title i {
            font-size: 1.3rem;
            color: #667eea;
        }
        
        .stat-card {
            background: #1e293b;
            border-radius: 20px;
            padding: 1.5rem;
            box-shadow: 0 10px 30px rgba(0,0,0,0.2);
            transition: transform 0.3s, box-shadow 0.3s;
            border: 1px solid rgba(102, 126, 234, 0.2);
        }
        
        .stat-card:hover {
            transform: translateY(-5px);
            box-shadow: 0 15px 40px rgba(0,0,0,0.3);
            border-color: rgba(102, 126, 234, 0.5);
        }
        
        .stat-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 1rem;
        }
        
        .stat-header i {
            font-size: 2rem;
            color: #667eea;
        }
        
        .stat-title {
            font-size: 0.85rem;
            text-transform: uppercase;
            letter-spacing: 1px;
            color: #888;
        }
        
        .stat-value {
            font-size: 2rem;
            font-weight: 800;
            color: #fff;
            margin: 0.5rem 0;
        }
        
        .stat-unit {
            font-size: 0.85rem;
            color: #888;
        }
        
        .relay-indicator {
            display: inline-block;
            width: 12px;
            height: 12px;
            border-radius: 50%;
            margin-right: 8px;
            animation: pulse 1.5s infinite;
        }
        
        .relay-on {
            background: #ef4444;
            box-shadow: 0 0 10px #ef4444;
        }
        
        .relay-off {
            background: #6b7280;
        }
        
        @keyframes pulse {
            0%, 100% { opacity: 1; }
            50% { opacity: 0.5; }
        }
        
        .two-column {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 1.5rem;
            margin-bottom: 1.5rem;
        }
        
        .chart-container {
            background: #1e293b;
            border-radius: 20px;
            padding: 1.5rem;
            box-shadow: 0 10px 30px rgba(0,0,0,0.2);
            border: 1px solid rgba(102, 126, 234, 0.2);
        }
        
        .chart-title {
            font-size: 1.1rem;
            font-weight: 600;
            margin-bottom: 1rem;
            color: #ccc;
        }
        
        .capacitor-bank {
            display: flex;
            justify-content: space-around;
            margin-top: 1rem;
        }
        
        .capacitor {
            text-align: center;
            padding: 1rem;
            background: #0f172a;
            border-radius: 15px;
            min-width: 100px;
        }
        
        .capacitor.active {
            border: 2px solid #10b981;
            background: rgba(16, 185, 129, 0.1);
        }
        
        .capacitor .capacitor-value {
            font-size: 1.2rem;
            font-weight: 700;
        }
        
        .capacitor .capacitor-status {
            font-size: 0.8rem;
            margin-top: 0.5rem;
        }
        
        .recommendations-container {
            background: #1e293b;
            border-radius: 20px;
            padding: 1.5rem;
            margin-bottom: 1.5rem;
            border: 1px solid rgba(102, 126, 234, 0.2);
        }
        
        .recommendation-card {
            background: #0f172a;
            border-radius: 15px;
            padding: 1rem;
            margin-bottom: 1rem;
            border-left: 4px solid;
        }
        
        .recommendation-card.critical { border-left-color: #dc2626; }
        .recommendation-card.warning { border-left-color: #f59e0b; }
        .recommendation-card.monitor { border-left-color: #3b82f6; }
        .recommendation-card.normal { border-left-color: #10b981; }
        .recommendation-card.performance { border-left-color: #8b5cf6; }
        
        .recommendation-title {
            font-weight: 700;
            margin-bottom: 0.5rem;
        }
        
        .recommendation-actions {
            list-style: none;
            margin-top: 0.5rem;
        }
        
        .recommendation-actions li {
            font-size: 0.85rem;
            color: #aaa;
            padding: 0.25rem 0;
            padding-left: 1.2rem;
            position: relative;
        }
        
        .recommendation-actions li:before {
            content: "→";
            position: absolute;
            left: 0;
            color: #667eea;
        }
        
        .priority-badge {
            display: inline-block;
            padding: 0.2rem 0.6rem;
            border-radius: 10px;
            font-size: 0.7rem;
            font-weight: 600;
            margin-left: 0.5rem;
        }
        
        .priority-high { background: #dc2626; color: white; }
        .priority-medium { background: #f59e0b; color: black; }
        .priority-low { background: #3b82f6; color: white; }
        
        .alerts-container {
            background: #1e293b;
            border-radius: 20px;
            padding: 1.5rem;
            margin-bottom: 1.5rem;
            border: 1px solid rgba(102, 126, 234, 0.2);
            max-height: 300px;
            overflow-y: auto;
        }
        
        .alert-item {
            background: #0f172a;
            border-radius: 10px;
            padding: 0.75rem;
            margin-bottom: 0.5rem;
            display: flex;
            align-items: center;
            gap: 0.75rem;
        }
        
        .alert-icon {
            width: 32px;
            height: 32px;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        
        .alert-icon.critical { background: #dc2626; }
        .alert-icon.warning { background: #f59e0b; }
        .alert-icon.info { background: #3b82f6; }
        
        .alert-content {
            flex: 1;
        }
        
        .alert-message {
            font-size: 0.85rem;
            font-weight: 500;
        }
        
        .alert-time {
            font-size: 0.7rem;
            color: #666;
        }
        
        .data-table-container {
            background: #1e293b;
            border-radius: 20px;
            padding: 1.5rem;
            box-shadow: 0 10px 30px rgba(0,0,0,0.2);
            margin-bottom: 1.5rem;
            overflow-x: auto;
            border: 1px solid rgba(102, 126, 234, 0.2);
        }
        
        .data-table {
            width: 100%;
            border-collapse: collapse;
        }
        
        .data-table th,
        .data-table td {
            padding: 0.75rem;
            text-align: left;
            border-bottom: 1px solid #334155;
        }
        
        .data-table th {
            background: #0f172a;
            font-weight: 600;
            color: #ccc;
        }
        
        .data-table tr:hover {
            background: #334155;
        }
        
        .analytics-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
            gap: 1.5rem;
            margin-bottom: 1.5rem;
        }
        
        .tariff-form {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.75rem;
            margin-bottom: 1rem;
        }
        
        .tariff-form label {
            display: block;
            font-size: 0.72rem;
            color: #888;
            margin-bottom: 0.25rem;
        }
        
        .tariff-form input {
            width: 100%;
            padding: 0.5rem;
            border-radius: 8px;
            border: 1px solid #334155;
            background: #0f172a;
            color: #eee;
            font-size: 0.85rem;
        }
        
        .btn-primary {
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: #fff;
            border: none;
            padding: 0.6rem 1rem;
            border-radius: 10px;
            font-weight: 600;
            font-size: 0.85rem;
            cursor: pointer;
            transition: opacity 0.2s;
        }
        
        .btn-primary:hover { opacity: 0.9; }
        
        .kpi-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.5rem;
            padding: 0.5rem 0;
            border-bottom: 1px solid #334155;
            font-size: 0.9rem;
        }
        
        .kpi-row:last-child { border-bottom: none; }
        .kpi-label { color: #888; }
        .kpi-value { font-weight: 700; color: #fff; }
        
        .progress {
            background: #0f172a;
            border-radius: 10px;
            height: 10px;
            overflow: hidden;
            margin-top: 0.4rem;
        }
        
        .progress-bar {
            height: 100%;
            border-radius: 10px;
            transition: width 0.4s ease;
        }
        
        .cap-health {
            background: #0f172a;
            border-radius: 12px;
            padding: 0.75rem;
            margin-bottom: 0.75rem;
        }
        
        .cap-health-header {
            display: flex;
            justify-content: space-between;
            font-size: 0.85rem;
            font-weight: 600;
            margin-bottom: 0.25rem;
        }
        
        .cap-health-meta {
            display: flex;
            justify-content: space-between;
            gap: 0.5rem;
            font-size: 0.7rem;
            color: #888;
            margin-top: 0.35rem;
        }
        
        .geo-map-wrap {
            position: relative;
            margin-top: 0.75rem;
        }
        
        .geo-map {
            width: 100%;
            height: 190px;
            border: 0;
            border-radius: 12px;
            display: block;
            background: #0f172a;
        }
        
        .geo-map-placeholder {
            position: absolute;
            inset: 0;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 0.4rem;
            background: #0f172a;
            border: 1px dashed #334155;
            border-radius: 12px;
            color: #888;
            font-size: 0.78rem;
            text-align: center;
            padding: 1rem;
        }
        
        .geo-map-placeholder i {
            font-size: 1.4rem;
            color: #667eea;
        }
        
        .geo-link {
            display: none;
            margin-top: 0.75rem;
            color: #667eea;
            font-size: 0.8rem;
            font-weight: 600;
            text-decoration: none;
        }
        
        .chat-toggle {
            position: fixed;
            right: 24px;
            bottom: 24px;
            width: 58px;
            height: 58px;
            border-radius: 50%;
            border: none;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: #fff;
            font-size: 1.4rem;
            cursor: pointer;
            box-shadow: 0 8px 24px rgba(102, 126, 234, 0.5);
            z-index: 2000;
        }
        
        .chat-toggle:hover { transform: scale(1.05); }
        
        .chat-panel {
            position: fixed;
            right: 24px;
            bottom: 92px;
            width: 350px;
            max-width: calc(100vw - 32px);
            height: 470px;
            max-height: calc(100vh - 140px);
            background: #1e293b;
            border: 1px solid rgba(102, 126, 234, 0.4);
            border-radius: 18px;
            box-shadow: 0 20px 50px rgba(0,0,0,0.5);
            display: none;
            flex-direction: column;
            overflow: hidden;
            z-index: 2000;
        }
        
        .chat-panel.open { display: flex; }
        
        .chat-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 0.9rem 1rem;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            font-weight: 700;
            font-size: 0.9rem;
        }
        
        .chat-header button {
            background: transparent;
            border: none;
            color: #fff;
            font-size: 1.2rem;
            cursor: pointer;
            line-height: 1;
        }
        
        .chat-messages {
            flex: 1;
            padding: 0.9rem;
            overflow-y: auto;
            display: flex;
            flex-direction: column;
            gap: 0.6rem;
        }
        
        .chat-msg {
            max-width: 85%;
            padding: 0.6rem 0.8rem;
            border-radius: 12px;
            font-size: 0.82rem;
            line-height: 1.4;
            white-space: pre-wrap;
            word-wrap: break-word;
        }
        
        .chat-msg.user {
            align-self: flex-end;
            background: #667eea;
            color: #fff;
            border-bottom-right-radius: 4px;
        }
        
        .chat-msg.bot {
            align-self: flex-start;
            background: #0f172a;
            color: #ddd;
            border-bottom-left-radius: 4px;
        }
        
        .chat-msg.typing { color: #888; font-style: italic; }
        
        .chat-quick {
            display: flex;
            flex-wrap: wrap;
            gap: 0.4rem;
            padding: 0.6rem 0.75rem 0;
            max-height: 112px;
            overflow-y: auto;
        }
        
        .chat-chip {
            background: #0f172a;
            border: 1px solid #334155;
            color: #bbb;
            border-radius: 14px;
            padding: 0.35rem 0.6rem;
            font-size: 0.72rem;
            cursor: pointer;
        }
        
        .chat-chip:hover {
            border-color: #667eea;
            color: #fff;
        }
        
        .chat-input-row {
            display: flex;
            gap: 0.5rem;
            padding: 0.75rem;
            border-top: 1px solid #334155;
        }
        
        .chat-input {
            flex: 1;
            padding: 0.6rem 0.75rem;
            border-radius: 10px;
            border: 1px solid #334155;
            background: #0f172a;
            color: #eee;
            font-size: 0.85rem;
        }
        
        .chat-send {
            width: 42px;
            border: none;
            border-radius: 10px;
            background: #667eea;
            color: #fff;
            cursor: pointer;
        }
        
        @media (max-width: 768px) {
            .two-column {
                grid-template-columns: 1fr;
            }
            
            .tariff-form {
                grid-template-columns: 1fr;
            }
            
            .dashboard-container {
                padding: 0 1rem;
            }
            
            .stats-grid {
                grid-template-columns: 1fr;
            }
        }
        
        .loading {
            text-align: center;
            padding: 2rem;
        }
        
        .spinner {
            border: 3px solid #334155;
            border-top: 3px solid #667eea;
            border-radius: 50%;
            width: 40px;
            height: 40px;
            animation: spin 1s linear infinite;
            margin: 0 auto;
        }
        
        @keyframes spin {
            0% { transform: rotate(0deg); }
            100% { transform: rotate(360deg); }
        }
    </style>
</head>
<body>
    <div class="header">
        <div class="header-content">
            <div class="logo">
                <h1>⚡ POWER FACTOR CORRECTION MONITOR v3.1</h1>
                <p>Real-time PF Monitoring & Automatic Correction | Target PF: 0.95</p>
            </div>
            <div class="status-badge">
                <div class="badge online" id="connectionStatus">
                    <i class="fas fa-circle"></i> Connected
                </div>
                <div class="badge" id="pfQualityBadge">
                    <i class="fas fa-chart-line"></i> Loading...
                </div>
            </div>
        </div>
    </div>
    
    <div class="dashboard-container">
        <!-- PF Gauge Card -->
        <div class="pf-card">
            <div class="pf-gauge">
                <canvas id="pfGauge" width="200" height="200"></canvas>
                <div class="pf-value">
                    <span id="pfValue">0.00</span>
                </div>
            </div>
            <div class="pf-label">Power Factor | Target: <span id="targetPf">0.95</span></div>
            <div style="margin-top: 1rem;" id="pfStatusText">
                <span class="relay-indicator" id="relayIndicator"></span>
                <span id="relayStatusText">Capacitors: OFF</span>
            </div>
        </div>
        
        <!-- Stats Grid -->
        <div class="stats-grid">
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Voltage</span>
                    <i class="fas fa-bolt"></i>
                </div>
                <div class="stat-value" id="voltage">230.0</div>
                <div class="stat-unit">Volts (V)</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Current</span>
                    <i class="fas fa-waveform"></i>
                </div>
                <div class="stat-value" id="current">0.00</div>
                <div class="stat-unit">Amperes (A)</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Real Power</span>
                    <i class="fas fa-plug"></i>
                </div>
                <div class="stat-value" id="realPower">0.0</div>
                <div class="stat-unit">Watts (W)</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Reactive Power</span>
                    <i class="fas fa-bolt"></i>
                </div>
                <div class="stat-value" id="reactivePower">0.0</div>
                <div class="stat-unit">Volt-Amperes Reactive (VAR)</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Apparent Power</span>
                    <i class="fas fa-chart-line"></i>
                </div>
                <div class="stat-value" id="apparentPower">0.0</div>
                <div class="stat-unit">Volt-Amperes (VA)</div>
            </div>
        </div>
        
        <!-- Energy and Load Stats -->
        <div class="stats-grid">
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Energy Consumed</span>
                    <i class="fas fa-charging-station"></i>
                </div>
                <div class="stat-value" id="energy">0.00</div>
                <div class="stat-unit" id="energyUnit">kWh</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Load Status</span>
                    <i class="fas fa-weight-hanging"></i>
                </div>
                <div class="stat-value" id="loadStatus">NONE</div>
                <div class="stat-unit">Current Load Level</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">Total Capacitance</span>
                    <i class="fas fa-microchip"></i>
                </div>
                <div class="stat-value" id="totalCap">0</div>
                <div class="stat-unit">Microfarads (μF)</div>
            </div>
            
            <div class="stat-card">
                <div class="stat-header">
                    <span class="stat-title">PF Quality</span>
                    <i class="fas fa-star"></i>
                </div>
                <div class="stat-value" id="pfQuality">POOR</div>
                <div class="stat-unit">Power Factor Rating</div>
            </div>
        </div>
        
        <!-- Capacitor Bank Status -->
        <div class="chart-container">
            <div class="chart-title">
                <i class="fas fa-microchip"></i> Capacitor Bank Status
            </div>
            <div class="capacitor-bank" id="capacitorBank">
                <div class="capacitor" id="cap1">
                    <div class="capacitor-value">3 μF</div>
                    <div class="capacitor-status">OFF</div>
                </div>
                <div class="capacitor" id="cap2">
                    <div class="capacitor-value">6 μF</div>
                    <div class="capacitor-status">OFF</div>
                </div>
                <div class="capacitor" id="cap3">
                    <div class="capacitor-value">3 μF</div>
                    <div class="capacitor-status">OFF</div>
                </div>
            </div>
        </div>
        
        <!-- Analytics: Cost, Savings, Demand & Maintenance -->
        <div class="analytics-grid">
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-coins"></i> Energy Cost &amp; PF Penalty
                </div>
                <div class="tariff-form">
                    <div>
                        <label>Energy Rate (per kWh)</label>
                        <input type="number" step="0.001" id="tariffEnergyRate">
                    </div>
                    <div>
                        <label>Currency Symbol</label>
                        <input type="text" id="tariffCurrency" maxlength="4">
                    </div>
                    <div>
                        <label>PF Penalty Threshold</label>
                        <input type="number" step="0.01" id="tariffThreshold">
                    </div>
                    <div>
                        <label>Penalty per 0.01 below</label>
                        <input type="number" step="0.001" id="tariffPenaltyRate">
                    </div>
                    <div>
                        <label>Baseline PF (uncorrected)</label>
                        <input type="number" step="0.01" id="tariffBaseline">
                    </div>
                    <div>
                        <label>Line-loss Factor</label>
                        <input type="number" step="0.01" id="tariffLoss">
                    </div>
                </div>
                <button class="btn-primary" id="saveTariffBtn" style="width: 100%; margin-bottom: 1rem;">Save Tariff</button>
                <div class="kpi-row"><span class="kpi-label">Energy Consumed</span><span class="kpi-value" id="costEnergy">0.000 kWh</span></div>
                <div class="kpi-row"><span class="kpi-label">Energy Cost</span><span class="kpi-value" id="costTotal">--</span></div>
                <div class="kpi-row"><span class="kpi-label">PF Penalty</span><span class="kpi-value" id="costPenalty">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Savings From Correction</span><span class="kpi-value" id="costSavings" style="color: #10b981;">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Projected Monthly Cost</span><span class="kpi-value" id="costMonthly">--</span></div>
            </div>
            
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-gauge-high"></i> Peak Demand &amp; Load Profile
                </div>
                <div class="kpi-row"><span class="kpi-label">Current Demand (window)</span><span class="kpi-value" id="demandCurrent">0.000 kW</span></div>
                <div class="kpi-row"><span class="kpi-label">Peak Demand</span><span class="kpi-value" id="demandPeak">0.000 kW</span></div>
                <div class="kpi-row"><span class="kpi-label">Peak Demand Time</span><span class="kpi-value" id="demandPeakTime" style="font-size: 0.75rem;">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Peak Current</span><span class="kpi-value" id="demandPeakCurrent">0.00 A</span></div>
                <div class="kpi-row"><span class="kpi-label">Peak Power</span><span class="kpi-value" id="demandPeakPower">0.0 W</span></div>
                <div class="chart-title" style="margin-top: 1rem;">
                    <i class="fas fa-chart-column"></i> Hourly Load Profile
                </div>
                <canvas id="loadProfileChart" height="150"></canvas>
            </div>
            
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-screwdriver-wrench"></i> Predictive Maintenance
                </div>
                <div id="maintenanceList">
                    <div class="loading"><div class="spinner"></div> Loading...</div>
                </div>
            </div>
            
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-location-dot"></i> Site Location (Browser)
                </div>
                <div class="kpi-row"><span class="kpi-label">Status</span><span class="kpi-value" id="geoStatus">Waiting...</span></div>
                <div class="kpi-row"><span class="kpi-label">Place</span><span class="kpi-value" id="geoPlace" style="font-size: 0.8rem;">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Coordinates</span><span class="kpi-value" id="geoCoords" style="font-size: 0.75rem;">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Accuracy</span><span class="kpi-value" id="geoAccuracy">--</span></div>
                <a class="geo-link" id="geoMapLink" href="#" target="_blank" rel="noopener">Open in OpenStreetMap</a>
                <div class="geo-map-wrap">
                    <div class="geo-map-placeholder" id="geoMapPlaceholder">
                        <i class="fas fa-map-location-dot"></i>
                        <span id="geoMapPlaceholderText">Enable browser location to load the map</span>
                    </div>
                    <iframe class="geo-map" id="geoMap" loading="lazy" title="Location map"></iframe>
                </div>
            </div>
            
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-sliders-h"></i> Device Control
                </div>
                <div class="kpi-row"><span class="kpi-label">Device</span><span class="kpi-value" id="devId">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Connection</span><span class="kpi-value" id="devOnline">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Last Seen</span><span class="kpi-value" id="devLastSeen" style="font-size: 0.75rem;">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Telemetry Packets</span><span class="kpi-value" id="devPackets">0</span></div>
                <div class="tariff-form" style="margin-top: 1rem;">
                    <div><label>Target PF</label><input type="number" step="0.01" id="cfgTargetPf"></div>
                    <div><label>PF Deadband</label><input type="number" step="0.01" id="cfgDeadband"></div>
                    <div><label>Current Critical (A)</label><input type="number" step="0.1" id="cfgCurrentCritical"></div>
                    <div><label>Mode</label><select id="cfgMode" style="width: 100%; padding: 0.5rem; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #eee; font-size: 0.85rem;"><option value="auto">Auto</option><option value="manual">Manual</option></select></div>
                    <div><label>Manual Step</label><input type="number" step="1" min="0" max="5" id="cfgManualStep"></div>
                    <div><label>Sample Interval (ms)</label><input type="number" step="500" id="cfgSampleMs"></div>
                    <div><label>Cap 1 (uF)</label><input type="number" step="0.5" id="cfgCap1"></div>
                    <div><label>Cap 2 (uF)</label><input type="number" step="0.5" id="cfgCap2"></div>
                    <div><label>Cap 3 (uF)</label><input type="number" step="0.5" id="cfgCap3"></div>
                    <div><label>Grid Freq (Hz)</label><input type="number" step="1" id="cfgGridFreq"></div>
                </div>
                <div style="display: flex; gap: 0.5rem;">
                    <button class="btn-primary" id="saveConfigBtn" style="flex: 1;">Save Config</button>
                    <button class="btn-primary" id="resetTripBtn" style="flex: 1; background: #ef4444;">Reset Trip</button>
                </div>
            </div>
            
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-arrow-trend-up"></i> Power Factor Progression
                </div>
                <div class="kpi-row"><span class="kpi-label">Initial PF (on load)</span><span class="kpi-value" id="initialPf" style="color: #f59e0b;">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Current PF</span><span class="kpi-value" id="progCurrentPf">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Phase</span><span class="kpi-value" id="pfPhaseText">--</span></div>
                <div class="kpi-row"><span class="kpi-label">Target PF</span><span class="kpi-value" id="progTargetPf">0.95</span></div>
                <div class="kpi-row"><span class="kpi-label">Initial PF Captured</span><span class="kpi-value" id="initialPfTime" style="font-size: 0.72rem;">--</span></div>
                <div class="progress" style="margin-top: 0.75rem;">
                    <div class="progress-bar" id="pfProgBar" style="width: 0%; background: #f59e0b;"></div>
                </div>
            </div>
        </div>
        
        <!-- Charts -->
        <div class="two-column">
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-chart-line"></i> Real-time Trends
                </div>
                <canvas id="trendChart"></canvas>
            </div>
            
            <div class="chart-container">
                <div class="chart-title">
                    <i class="fas fa-chart-pie"></i> Power Analysis
                </div>
                <canvas id="powerChart"></canvas>
            </div>
        </div>
        
        <!-- Recommendations Section -->
        <div class="recommendations-container">
            <div class="chart-title">
                <i class="fas fa-lightbulb"></i> SMART RECOMMENDATIONS
            </div>
            <div id="recommendationsList">
                <div class="loading"><div class="spinner"></div> Loading recommendations...</div>
            </div>
        </div>
        
        <!-- Alerts Section -->
        <div class="alerts-container">
            <div class="chart-title">
                <i class="fas fa-bell"></i> LIVE ALERTS
            </div>
            <div id="alertsList">
                <div style="text-align: center; color: #666;">No alerts</div>
            </div>
        </div>
        
        <!-- Data Table -->
        <div class="data-table-container">
            <div class="chart-title">
                <i class="fas fa-table"></i> Live Data Stream
            </div>
            <table class="data-table" id="dataTable">
                <thead>
                    <tr>
                        <th>Time</th>
                        <th>Voltage (V)</th>
                        <th>Current (A)</th>
                        <th>Power Factor</th>
                        <th>Real Power (W)</th>
                        <th>Capacitors</th>
                        <th>PF Quality</th>
                    </tr>
                </thead>
                <tbody id="tableBody">
                    <tr>
                        <td colspan="7" class="loading">
                            <div class="spinner"></div>
                            Waiting for data...
                        </td>
                    </tr>
                </tbody>
            </table>
        </div>
    </div>
    
    <!-- AI Assistant Chat -->
    <button class="chat-toggle" id="chatToggle" title="APFC AI Assistant">
        <i class="fas fa-robot"></i>
    </button>
    <div class="chat-panel" id="chatPanel">
        <div class="chat-header">
            <span><i class="fas fa-robot"></i> APFC AI Assistant</span>
            <button id="chatClose" title="Close">&times;</button>
        </div>
        <div class="chat-messages" id="chatMessages">
            <div class="chat-msg bot">Hi! Ask me about your power factor, energy cost, savings, peak demand, or capacitor health.</div>
        </div>
        <div class="chat-quick" id="chatQuick"></div>
        <form class="chat-input-row" id="chatForm">
            <input class="chat-input" id="chatInput" placeholder="Ask a question..." autocomplete="off">
            <button class="chat-send" type="submit" title="Send"><i class="fas fa-paper-plane"></i></button>
        </form>
    </div>
    
    <script>
        // Socket.IO connection (polling is the most stable transport with gthread)
        const socket = io({
            transports: ['polling'],
            reconnection: true,
            reconnectionAttempts: Infinity,
            reconnectionDelay: 1000,
            reconnectionDelayMax: 5000,
            timeout: 20000
        });
        
        // Chart variables
        let trendChart, powerChart, gaugeCanvas, loadProfileChart;
        
        // Initialize charts
        function initCharts() {
            // Trend Chart
            const ctx = document.getElementById('trendChart').getContext('2d');
            trendChart = new Chart(ctx, {
                type: 'line',
                data: {
                    labels: [],
                    datasets: [{
                        label: 'Current (A)',
                        data: [],
                        borderColor: '#667eea',
                        backgroundColor: 'rgba(102, 126, 234, 0.1)',
                        tension: 0.4,
                        fill: true,
                        yAxisID: 'y'
                    }, {
                        label: 'Power Factor',
                        data: [],
                        borderColor: '#f59e0b',
                        backgroundColor: 'rgba(245, 158, 11, 0.1)',
                        tension: 0.4,
                        fill: true,
                        yAxisID: 'y1'
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: true,
                    plugins: {
                        legend: { position: 'top', labels: { color: '#ccc' } }
                    },
                    scales: {
                        y: {
                            title: { display: true, text: 'Current (A)', color: '#ccc' },
                            grid: { color: '#334155' },
                            ticks: { color: '#ccc' }
                        },
                        y1: {
                            position: 'right',
                            title: { display: true, text: 'Power Factor', color: '#ccc' },
                            grid: { drawOnChartArea: false },
                            ticks: { color: '#ccc', min: 0, max: 1 }
                        },
                        x: {
                            grid: { color: '#334155' },
                            ticks: { color: '#ccc' }
                        }
                    }
                }
            });
            
            // Power Chart (Pie)
            const powerCtx = document.getElementById('powerChart').getContext('2d');
            powerChart = new Chart(powerCtx, {
                type: 'doughnut',
                data: {
                    labels: ['Real Power (W)', 'Reactive Power (VAR)'],
                    datasets: [{
                        data: [0, 0],
                        backgroundColor: ['#10b981', '#ef4444'],
                        borderWidth: 0
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: true,
                    plugins: {
                        legend: { position: 'bottom', labels: { color: '#ccc' } }
                    }
                }
            });
            
            // Hourly Load Profile
            const lpCtx = document.getElementById('loadProfileChart').getContext('2d');
            loadProfileChart = new Chart(lpCtx, {
                type: 'bar',
                data: {
                    labels: [],
                    datasets: [{
                        label: 'Avg Power (W)',
                        data: [],
                        backgroundColor: 'rgba(102, 126, 234, 0.7)',
                        borderRadius: 6
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: true,
                    plugins: { legend: { display: false } },
                    scales: {
                        y: {
                            title: { display: true, text: 'Watts', color: '#ccc' },
                            grid: { color: '#334155' },
                            ticks: { color: '#ccc' }
                        },
                        x: {
                            grid: { display: false },
                            ticks: { color: '#888', maxRotation: 0, autoSkip: true }
                        }
                    }
                }
            });
            
            // PF Gauge
            gaugeCanvas = document.getElementById('pfGauge').getContext('2d');
            drawGauge(0);
        }
        
        function drawGauge(pf) {
            const ctx = gaugeCanvas;
            const width = 200;
            const height = 200;
            
            ctx.clearRect(0, 0, width, height);
            
            const startAngle = -Math.PI / 2;
            const endAngle = Math.PI / 2;
            
            // Background arc
            ctx.beginPath();
            ctx.arc(width/2, height/2, 80, startAngle, endAngle);
            ctx.strokeStyle = '#334155';
            ctx.lineWidth = 20;
            ctx.stroke();
            
            // Colored arc based on PF
            const angle = startAngle + (pf * Math.PI);
            ctx.beginPath();
            ctx.arc(width/2, height/2, 80, startAngle, angle);
            
            if (pf >= 0.95) ctx.strokeStyle = '#10b981';
            else if (pf >= 0.90) ctx.strokeStyle = '#3b82f6';
            else if (pf >= 0.85) ctx.strokeStyle = '#f59e0b';
            else ctx.strokeStyle = '#ef4444';
            
            ctx.lineWidth = 20;
            ctx.stroke();
            
            // Draw tick marks
            for (let i = 0; i <= 10; i++) {
                const tickPF = i / 10;
                const tickAngle = startAngle + (tickPF * Math.PI);
                const x1 = width/2 + 70 * Math.cos(tickAngle);
                const y1 = height/2 + 70 * Math.sin(tickAngle);
                const x2 = width/2 + 80 * Math.cos(tickAngle);
                const y2 = height/2 + 80 * Math.sin(tickAngle);
                
                ctx.beginPath();
                ctx.moveTo(x1, y1);
                ctx.lineTo(x2, y2);
                ctx.strokeStyle = '#666';
                ctx.lineWidth = 2;
                ctx.stroke();
            }
        }
        
        // Current data storage
        let currentData = {};
        
        // Socket event listeners (debounced + HTTP polling fallback)
        let disconnectTimer = null;
        let fallbackTimer = null;
        
        function setConnectionBadge(connected) {
            const el = document.getElementById('connectionStatus');
            if (!el) return;
            if (connected) {
                el.innerHTML = '<i class="fas fa-circle"></i> Connected';
                el.classList.add('online');
                el.classList.remove('warning');
            } else {
                el.innerHTML = '<i class="fas fa-circle"></i> Reconnecting...';
                el.classList.remove('online');
                el.classList.add('warning');
            }
        }
        
        function startFallbackPolling() {
            if (fallbackTimer) return;
            fallbackTimer = setInterval(function() {
                fetch('/api/current-data').then(r => r.json())
                    .then(d => { if (d.success && d.data) updateDashboard(d.data); })
                    .catch(() => {});
                fetch('/api/analytics').then(r => r.json())
                    .then(d => { if (d.success && d.analytics) updateAnalytics(d.analytics); })
                    .catch(() => {});
                loadDeviceStatus();
            }, 3000);
        }
        
        function stopFallbackPolling() {
            if (fallbackTimer) {
                clearInterval(fallbackTimer);
                fallbackTimer = null;
            }
        }
        
        socket.on('connect', function() {
            console.log('Connected to server');
            if (disconnectTimer) { clearTimeout(disconnectTimer); disconnectTimer = null; }
            setConnectionBadge(true);
            stopFallbackPolling();
        });
        
        socket.on('disconnect', function() {
            console.log('Disconnected from server');
            if (disconnectTimer) clearTimeout(disconnectTimer);
            disconnectTimer = setTimeout(function() {
                setConnectionBadge(false);
                startFallbackPolling();
                disconnectTimer = null;
            }, 4000);
        });
        
        socket.on('connect_error', function() {
            if (!socket.connected && !disconnectTimer) {
                disconnectTimer = setTimeout(function() {
                    setConnectionBadge(false);
                    startFallbackPolling();
                    disconnectTimer = null;
                }, 4000);
            }
        });
        
        socket.on('data_update', function(data) {
            currentData = data;
            updateDashboard(data);
        });
        
        socket.on('recommendations_update', function(data) {
            updateRecommendations(data.recommendations);
        });
        
        socket.on('new_alert', function(alert) {
            addAlert(alert);
        });
        
        socket.on('analytics_update', function(data) {
            if (data) updateAnalytics(data.analytics || data);
        });
        
        function getPf(data) {
            let pf = Number(data.power_factor);
            if (!isFinite(pf)) pf = 0;
            if (!(Number(data.current) > 0.05)) pf = 0;  // no current -> PF 0.00
            return pf;
        }
        
        function updateDashboard(data) {
            // Update basic values
            document.getElementById('voltage').innerHTML = (data.voltage || 230).toFixed(1);
            document.getElementById('current').innerHTML = (data.current || 0).toFixed(2);
            document.getElementById('realPower').innerHTML = (data.real_power || 0).toFixed(1);
            document.getElementById('apparentPower').innerHTML = (data.apparent_power || 0).toFixed(1);
            document.getElementById('reactivePower').innerHTML = (data.reactive_power || 0).toFixed(1);
            document.getElementById('targetPf').innerHTML = (data.target_pf || 0.95).toFixed(3);
            document.getElementById('totalCap').innerHTML = (data.total_capacitance || 0).toFixed(0);
            
            // Update PF
            const pf = getPf(data);
            document.getElementById('pfValue').innerHTML = pf.toFixed(3);
            drawGauge(pf);
            
            // Update Initial PF / progression
            const initialPf = (data.initial_pf !== undefined && data.initial_pf !== null) ? Number(data.initial_pf) : 0;
            const initialPfEl = document.getElementById('initialPf');
            if (initialPfEl) initialPfEl.textContent = initialPf > 0 ? initialPf.toFixed(2) : '--';
            const progCurrent = document.getElementById('progCurrentPf');
            if (progCurrent) progCurrent.textContent = pf.toFixed(2);
            const progTarget = document.getElementById('progTargetPf');
            if (progTarget) progTarget.textContent = (data.target_pf || 0.95).toFixed(2);
            const phaseEl = document.getElementById('pfPhaseText');
            if (phaseEl) {
                const phaseMap = {
                    'no_load': 'No Load (PF 0.00)',
                    'initial': 'Initial (uncorrected)',
                    'correcting': 'Correcting (cap 1)',
                    'normal': 'Normal (corrected)',
                    'surge_drop': 'Surge (PF dropping)',
                    'surge_correcting': 'Correcting surge (cap 2)',
                    'normal_surge': 'Normal (post-surge)'
                };
                phaseEl.textContent = phaseMap[data.pf_phase] || (data.pf_phase || '--');
            }
            const initialTimeEl = document.getElementById('initialPfTime');
            if (initialTimeEl) initialTimeEl.textContent = data.initial_pf_time || '--';
            const progBar = document.getElementById('pfProgBar');
            if (progBar) {
                const pct = Math.max(0, Math.min(100, pf * 100));
                progBar.style.width = pct + '%';
                progBar.style.background = pf >= 0.95 ? '#10b981' : pf >= 0.90 ? '#3b82f6' : pf >= 0.85 ? '#f59e0b' : '#ef4444';
            }
            
            // Update Energy
            const energy = data.energy_kwh || data.energy_wh / 1000 || 0;
            if (energy < 100) {
                document.getElementById('energy').innerHTML = energy.toFixed(2);
                document.getElementById('energyUnit').innerHTML = 'kWh';
            } else {
                document.getElementById('energy').innerHTML = (energy / 1000).toFixed(2);
                document.getElementById('energyUnit').innerHTML = 'MWh';
            }
            
            // Update Load Status
            document.getElementById('loadStatus').innerHTML = data.load_status || 'NONE';
            
            // Update PF Quality
            const pfQuality = data.pf_quality || 'POOR';
            document.getElementById('pfQuality').innerHTML = pfQuality;
            
            // Update PF Quality Badge
            const pfBadge = document.getElementById('pfQualityBadge');
            pfBadge.className = 'badge';
            if (pf >= 0.95) {
                pfBadge.classList.add('excellent');
                pfBadge.innerHTML = '<i class="fas fa-trophy"></i> EXCELLENT PF';
            } else if (pf >= 0.90) {
                pfBadge.classList.add('good');
                pfBadge.innerHTML = '<i class="fas fa-check"></i> GOOD PF';
            } else if (pf >= 0.85) {
                pfBadge.classList.add('acceptable');
                pfBadge.innerHTML = '<i class="fas fa-exclamation-triangle"></i> ACCEPTABLE PF';
            } else {
                pfBadge.classList.add('poor');
                pfBadge.innerHTML = '<i class="fas fa-exclamation-circle"></i> POOR PF';
            }
            
            // Update Capacitor Bank Display
            const cap1Active = data.cap1_state || false;
            const cap2Active = data.cap2_state || false;
            const cap3Active = data.cap3_state || false;
            
            const cap1Div = document.getElementById('cap1');
            const cap2Div = document.getElementById('cap2');
            const cap3Div = document.getElementById('cap3');
            
            if (cap1Active) {
                cap1Div.classList.add('active');
                cap1Div.querySelector('.capacitor-status').innerHTML = '✅ ON';
            } else {
                cap1Div.classList.remove('active');
                cap1Div.querySelector('.capacitor-status').innerHTML = '⚫ OFF';
            }
            
            if (cap2Active) {
                cap2Div.classList.add('active');
                cap2Div.querySelector('.capacitor-status').innerHTML = '✅ ON';
            } else {
                cap2Div.classList.remove('active');
                cap2Div.querySelector('.capacitor-status').innerHTML = '⚫ OFF';
            }
            
            if (cap3Active) {
                cap3Div.classList.add('active');
                cap3Div.querySelector('.capacitor-status').innerHTML = '✅ ON';
            } else {
                cap3Div.classList.remove('active');
                cap3Div.querySelector('.capacitor-status').innerHTML = '⚫ OFF';
            }
            
            // Update Relay Status
            const relayIndicator = document.getElementById('relayIndicator');
            const relayText = document.getElementById('relayStatusText');
            const anyActive = cap1Active || cap2Active || cap3Active;
            
            if (anyActive) {
                relayIndicator.className = 'relay-indicator relay-on';
                let capList = [];
                if (cap1Active) capList.push('3μF');
                if (cap2Active) capList.push('6μF');
                if (cap3Active) capList.push('3μF');
                relayText.innerHTML = `🔴 Capacitors ON: ${capList.join(' + ')} (${data.total_capacitance || 0}μF total)`;
            } else {
                relayIndicator.className = 'relay-indicator relay-off';
                relayText.innerHTML = '⚫ Capacitors OFF - No correction';
            }
            
            // Update PF Status Text color
            const pfStatusText = document.getElementById('pfStatusText');
            if (pf >= 0.95) pfStatusText.style.color = '#10b981';
            else if (pf >= 0.90) pfStatusText.style.color = '#3b82f6';
            else if (pf >= 0.85) pfStatusText.style.color = '#f59e0b';
            else pfStatusText.style.color = '#ef4444';
            
            // Update Power Chart
            const reactivePower = Math.max(0, (data.apparent_power || 0) - (data.real_power || 0));
            powerChart.data.datasets[0].data = [data.real_power || 0, reactivePower];
            powerChart.update();
            
            // Update Trend Chart
            updateTrendChart(data);
            
            // Update Table
            updateTable(data);
        }
        
        function updateTrendChart(data) {
            const now = new Date().toLocaleTimeString();
            
            if (trendChart.data.labels.length > 20) {
                trendChart.data.labels.shift();
                trendChart.data.datasets[0].data.shift();
                trendChart.data.datasets[1].data.shift();
            }
            
            trendChart.data.labels.push(now);
            trendChart.data.datasets[0].data.push(data.current || 0);
            trendChart.data.datasets[1].data.push(getPf(data));
            trendChart.update();
        }
        
        function updateTable(data) {
            const tableBody = document.getElementById('tableBody');
            const newRow = document.createElement('tr');
            
            const now = new Date().toLocaleTimeString();
            const pf = getPf(data);
            let pfColor = '#10b981';
            if (pf < 0.85) pfColor = '#ef4444';
            else if (pf < 0.90) pfColor = '#f59e0b';
            else if (pf < 0.95) pfColor = '#3b82f6';
            
            const capStatus = [];
            if (data.cap1_state) capStatus.push('3');
            if (data.cap2_state) capStatus.push('6');
            if (data.cap3_state) capStatus.push('3');
            const capText = capStatus.length > 0 ? capStatus.join('+') + 'μF' : 'OFF';
            
            newRow.innerHTML = `
                <td>${now}</td>
                <td>${(data.voltage || 230).toFixed(1)}</td>
                <td>${(data.current || 0).toFixed(2)}</td>
                <td style="color: ${pfColor}; font-weight: 600;">${pf.toFixed(3)}</td>
                <td>${(data.real_power || 0).toFixed(1)}</td>
                <td>${capText}</td>
                <td style="color: ${pfColor};">${data.pf_quality || 'POOR'}</td>
            `;
            
            tableBody.insertBefore(newRow, tableBody.firstChild);
            while (tableBody.children.length > 10) {
                tableBody.removeChild(tableBody.lastChild);
            }
        }
        
        function updateRecommendations(recommendations) {
            const container = document.getElementById('recommendationsList');
            if (!recommendations || recommendations.length === 0) {
                container.innerHTML = '<div style="text-align: center; color: #666;">No recommendations at this time</div>';
                return;
            }
            
            let html = '';
            for (let rec of recommendations) {
                const type = rec.type || 'normal';
                const priority = rec.priority || 'NORMAL';
                let priorityClass = '';
                if (priority === 'HIGH') priorityClass = 'priority-high';
                else if (priority === 'MEDIUM') priorityClass = 'priority-medium';
                else if (priority === 'LOW') priorityClass = 'priority-low';
                
                html += `
                    <div class="recommendation-card ${type}">
                        <div class="recommendation-title">
                            ${rec.message}
                            <span class="priority-badge ${priorityClass}">${priority}</span>
                        </div>
                        <ul class="recommendation-actions">
                            ${rec.actions.map(action => `<li>${action}</li>`).join('')}
                        </ul>
                    </div>
                `;
            }
            container.innerHTML = html;
        }
        
        function money(value) {
            const sym = window.__currencySymbol || '';
            return sym + Number(value || 0).toFixed(2);
        }
        
        function updateAnalytics(a) {
            if (!a) return;
            window.__currencySymbol = a.currency_symbol || '';
            
            const setVal = (id, val) => {
                const el = document.getElementById(id);
                if (el && document.activeElement !== el) el.value = val;
            };
            setVal('tariffEnergyRate', a.energy_rate);
            setVal('tariffCurrency', a.currency_symbol);
            setVal('tariffThreshold', a.pf_penalty_threshold);
            setVal('tariffPenaltyRate', a.pf_penalty_rate);
            setVal('tariffBaseline', a.baseline_pf);
            setVal('tariffLoss', a.loss_factor);
            
            document.getElementById('costEnergy').textContent = (a.energy_kwh || 0).toFixed(3) + ' kWh';
            document.getElementById('costTotal').textContent = money(a.energy_cost_total);
            document.getElementById('costPenalty').textContent = money(a.pf_penalty_total);
            document.getElementById('costSavings').textContent = money(a.savings_total);
            document.getElementById('costMonthly').textContent = money(a.estimated_monthly_cost);
            
            document.getElementById('demandCurrent').textContent = (a.current_demand_kw || 0).toFixed(3) + ' kW';
            document.getElementById('demandPeak').textContent = (a.peak_demand_kw || 0).toFixed(3) + ' kW';
            document.getElementById('demandPeakTime').textContent = a.peak_demand_time || '--';
            document.getElementById('demandPeakCurrent').textContent = (a.peak_current_a || 0).toFixed(2) + ' A';
            document.getElementById('demandPeakPower').textContent = (a.peak_power_w || 0).toFixed(1) + ' W';
            
            if (loadProfileChart && a.hourly_profile) {
                loadProfileChart.data.labels = a.hourly_profile.map(h => h.hour + ':00');
                loadProfileChart.data.datasets[0].data = a.hourly_profile.map(h => h.avg_power_w);
                loadProfileChart.update();
            }
            
            const list = document.getElementById('maintenanceList');
            if (a.maintenance && a.maintenance.length) {
                list.innerHTML = a.maintenance.map(m => {
                    const color = m.health >= 90 ? '#10b981' : m.health >= 75 ? '#3b82f6' : m.health >= 50 ? '#f59e0b' : '#ef4444';
                    return `
                        <div class="cap-health">
                            <div class="cap-health-header">
                                <span>${m.label}</span>
                                <span style="color: ${color};">${m.health.toFixed(0)}% - ${m.status}</span>
                            </div>
                            <div class="progress">
                                <div class="progress-bar" style="width: ${m.health}%; background: ${color};"></div>
                            </div>
                            <div class="cap-health-meta">
                                <span>Relay ops: ${m.relay_ops}</span>
                                <span>Wear: ${m.wear.toFixed(1)}%</span>
                                <span>Effectiveness: ${(m.effectiveness * 100).toFixed(0)}%</span>
                            </div>
                        </div>
                    `;
                }).join('');
            }
            if (a.cap_values) {
                const setCapLabel = (sel, v) => {
                    const el = document.querySelector(sel + ' .capacitor-value');
                    if (el && v !== undefined && v !== null) el.textContent = Number(v).toFixed(0) + ' μF';
                };
                setCapLabel('#cap1', a.cap_values.cap1);
                setCapLabel('#cap2', a.cap_values.cap2);
                setCapLabel('#cap3', a.cap_values.cap3);
            }
        }
        
        document.getElementById('saveTariffBtn').addEventListener('click', function() {
            const payload = {
                energy_rate: parseFloat(document.getElementById('tariffEnergyRate').value) || 0,
                currency_symbol: document.getElementById('tariffCurrency').value || '',
                pf_penalty_threshold: parseFloat(document.getElementById('tariffThreshold').value) || 0.9,
                pf_penalty_rate: parseFloat(document.getElementById('tariffPenaltyRate').value) || 0,
                baseline_pf: parseFloat(document.getElementById('tariffBaseline').value) || 0.85,
                loss_factor: parseFloat(document.getElementById('tariffLoss').value) || 0
            };
            const btn = this;
            btn.textContent = 'Saving...';
            fetch('/api/tariff', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            })
                .then(res => res.json())
                .then(() => {
                    btn.textContent = 'Saved';
                    setTimeout(() => { btn.textContent = 'Save Tariff'; }, 1500);
                    return fetch('/api/analytics');
                })
                .then(res => res.json())
                .then(data => { if (data.success) updateAnalytics(data.analytics); })
                .catch(() => { btn.textContent = 'Save Tariff'; });
        });
        
        function addAlert(alert) {
            const container = document.getElementById('alertsList');
            const alertDiv = document.createElement('div');
            alertDiv.className = 'alert-item';
            
            let iconClass = 'info';
            if (alert.type === 'critical') iconClass = 'critical';
            else if (alert.type === 'warning') iconClass = 'warning';
            
            alertDiv.innerHTML = `
                <div class="alert-icon ${iconClass}">
                    <i class="fas fa-${alert.type === 'critical' ? 'exclamation-triangle' : alert.type === 'warning' ? 'exclamation' : 'bell'}" style="color: white;"></i>
                </div>
                <div class="alert-content">
                    <div class="alert-message">${alert.message}</div>
                    <div class="alert-time">${alert.timestamp}</div>
                </div>
            `;
            
            container.insertBefore(alertDiv, container.firstChild);
            while (container.children.length > 10) {
                container.removeChild(container.lastChild);
            }
        }
        
        // ---- Device status & remote control ----
        function setConfigValue(id, val) {
            const el = document.getElementById(id);
            if (el && document.activeElement !== el && val !== undefined && val !== null) el.value = val;
        }
        
        function updateDeviceStatus(status) {
            if (!status) return;
            const dev = status.device || status;
            document.getElementById('devId').textContent = dev.device_id || 'unknown';
            const onlineEl = document.getElementById('devOnline');
            onlineEl.textContent = dev.online ? 'Online' : 'Offline';
            onlineEl.style.color = dev.online ? '#10b981' : '#ef4444';
            document.getElementById('devLastSeen').textContent = dev.last_seen || 'never';
            document.getElementById('devPackets').textContent = dev.telemetry_count || 0;
            
            const cfg = dev.config || {};
            setConfigValue('cfgTargetPf', cfg.target_pf);
            setConfigValue('cfgDeadband', cfg.pf_deadband);
            setConfigValue('cfgCurrentCritical', cfg.current_critical_a);
            setConfigValue('cfgManualStep', cfg.manual_step);
            setConfigValue('cfgSampleMs', cfg.sample_interval_ms);
            setConfigValue('cfgCap1', cfg.cap1_uf);
            setConfigValue('cfgCap2', cfg.cap2_uf);
            setConfigValue('cfgCap3', cfg.cap3_uf);
            setConfigValue('cfgGridFreq', cfg.grid_freq);
            const modeEl = document.getElementById('cfgMode');
            if (modeEl && document.activeElement !== modeEl && cfg.mode) modeEl.value = cfg.mode;
        }
        
        function loadDeviceStatus() {
            fetch('/api/device/status')
                .then(res => res.json())
                .then(data => { if (data.success) updateDeviceStatus(data.device); })
                .catch(() => {});
        }
        
        document.getElementById('saveConfigBtn').addEventListener('click', function() {
            const payload = {
                target_pf: parseFloat(document.getElementById('cfgTargetPf').value),
                pf_deadband: parseFloat(document.getElementById('cfgDeadband').value),
                current_critical_a: parseFloat(document.getElementById('cfgCurrentCritical').value),
                mode: document.getElementById('cfgMode').value,
                manual_step: parseInt(document.getElementById('cfgManualStep').value, 10) || 0,
                sample_interval_ms: parseInt(document.getElementById('cfgSampleMs').value, 10) || 3000,
                cap1_uf: parseFloat(document.getElementById('cfgCap1').value),
                cap2_uf: parseFloat(document.getElementById('cfgCap2').value),
                cap3_uf: parseFloat(document.getElementById('cfgCap3').value),
                grid_freq: parseFloat(document.getElementById('cfgGridFreq').value)
            };
            const btn = this;
            btn.textContent = 'Saving...';
            fetch('/api/device/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            })
                .then(res => res.json())
                .finally(() => { btn.textContent = 'Save Config'; loadDeviceStatus(); });
        });
        
        document.getElementById('resetTripBtn').addEventListener('click', function() {
            const btn = this;
            btn.textContent = 'Sent...';
            fetch('/api/device/command', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: 'reset_trip' })
            })
                .then(res => res.json())
                .finally(() => { btn.textContent = 'Reset Trip'; });
        });
        
        socket.on('device_status_update', function(status) { updateDeviceStatus(status); });
        loadDeviceStatus();
        setInterval(loadDeviceStatus, 10000);
        
        // ---- Browser geolocation ----
        let siteLocation = null;
        
        function initGeolocation() {
            const statusEl = document.getElementById('geoStatus');
            if (!navigator.geolocation) {
                statusEl.textContent = 'Not supported';
                return;
            }
            statusEl.textContent = 'Requesting permission...';
            navigator.geolocation.getCurrentPosition(handleGeoSuccess, handleGeoError,
                { enableHighAccuracy: false, timeout: 10000, maximumAge: 600000 });
        }
        
        function handleGeoSuccess(pos) {
            const lat = pos.coords.latitude;
            const lon = pos.coords.longitude;
            const acc = pos.coords.accuracy;
            siteLocation = { lat: Number(lat.toFixed(4)), lon: Number(lon.toFixed(4)) };
            document.getElementById('geoStatus').textContent = 'Available';
            document.getElementById('geoCoords').textContent = lat.toFixed(4) + ', ' + lon.toFixed(4);
            document.getElementById('geoAccuracy').textContent = Math.round(acc) + ' m';
            
            const link = document.getElementById('geoMapLink');
            link.href = 'https://www.openstreetmap.org/?mlat=' + lat + '&mlon=' + lon + '#map=15/' + lat + '/' + lon;
            link.style.display = 'inline-block';
            
            const map = document.getElementById('geoMap');
            const d = 0.01;
            map.src = 'https://www.openstreetmap.org/export/embed.html?bbox=' +
                (lon - d) + '%2C' + (lat - d) + '%2C' + (lon + d) + '%2C' + (lat + d) +
                '&layer=mapnik&marker=' + lat + '%2C' + lon;
            const placeholder = document.getElementById('geoMapPlaceholder');
            if (placeholder) placeholder.style.display = 'none';
            
            fetch('https://api.bigdatacloud.net/data/reverse-geocode-client?latitude=' + lat +
                  '&longitude=' + lon + '&localityLanguage=en')
                .then(res => res.json())
                .then(g => {
                    const place = [g.city || g.locality, g.principalSubdivision, g.countryName]
                        .filter(Boolean).join(', ');
                    if (place) {
                        document.getElementById('geoPlace').textContent = place;
                        siteLocation.place = place;
                    }
                })
                .catch(() => {});
        }
        
        function handleGeoError(err) {
            const statusEl = document.getElementById('geoStatus');
            if (err.code === 1) statusEl.textContent = 'Permission denied';
            else if (err.code === 3) statusEl.textContent = 'Timed out';
            else statusEl.textContent = 'Unavailable';
            const ph = document.getElementById('geoMapPlaceholderText');
            if (ph) ph.textContent = 'Location unavailable - allow access and reload to view the map';
        }
        
        // ---- AI assistant chat ----
        const chatPanel = document.getElementById('chatPanel');
        const chatMessages = document.getElementById('chatMessages');
        
        document.getElementById('chatToggle').addEventListener('click', function() {
            chatPanel.classList.toggle('open');
            if (chatPanel.classList.contains('open')) document.getElementById('chatInput').focus();
        });
        
        document.getElementById('chatClose').addEventListener('click', function() {
            chatPanel.classList.remove('open');
        });
        
        function addChatMessage(text, who) {
            const div = document.createElement('div');
            div.className = 'chat-msg ' + who;
            div.textContent = text;
            chatMessages.appendChild(div);
            chatMessages.scrollTop = chatMessages.scrollHeight;
            return div;
        }
        
        // Programmed quick questions (each gets a live, data-aware answer)
        const quickQuestions = [
            'What is my power factor?',
            'How can I improve PF?',
            'How much have I saved?',
            'Which capacitor needs service?',
            'What is peak demand?',
            'Where am I?',
            'What is power factor?',
            'System status'
        ];
        
        const chatQuick = document.getElementById('chatQuick');
        quickQuestions.forEach(function(q) {
            const chip = document.createElement('button');
            chip.type = 'button';
            chip.className = 'chat-chip';
            chip.textContent = q;
            chip.addEventListener('click', function() { sendChatMessage(q); });
            chatQuick.appendChild(chip);
        });
        
        function sendChatMessage(text) {
            text = (text || '').trim();
            if (!text) return;
            addChatMessage(text, 'user');
            const typing = addChatMessage('Thinking...', 'bot typing');
            fetch('/api/chat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message: text, location: siteLocation })
            })
                .then(res => res.json())
                .then(data => {
                    typing.classList.remove('typing');
                    typing.textContent = data.reply || 'Sorry, I could not answer that.';
                    chatMessages.scrollTop = chatMessages.scrollHeight;
                })
                .catch(() => {
                    typing.classList.remove('typing');
                    typing.textContent = 'Connection error. Please try again.';
                });
        }
        
        document.getElementById('chatForm').addEventListener('submit', function(event) {
            event.preventDefault();
            const input = document.getElementById('chatInput');
            const text = input.value;
            input.value = '';
            sendChatMessage(text);
        });
        
        initGeolocation();
        
        // Fetch initial data
        fetch('/api/current-data')
            .then(res => res.json())
            .then(data => {
                if (data.success && data.data) {
                    updateDashboard(data.data);
                }
            });
        
        fetch('/api/recommendations')
            .then(res => res.json())
            .then(data => {
                if (data.success && data.recommendations) {
                    updateRecommendations(data.recommendations);
                }
            });
        
        fetch('/api/alerts')
            .then(res => res.json())
            .then(data => {
                if (data.success && data.alerts) {
                    data.alerts.forEach(alert => addAlert(alert));
                }
            });
        
        fetch('/api/analytics')
            .then(res => res.json())
            .then(data => {
                if (data.success && data.analytics) {
                    updateAnalytics(data.analytics);
                }
            });
        
        // Initialize charts when page loads
        initCharts();
    </script>
</body>
</html>
'''

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE)

@app.route('/api/data', methods=['POST'])
@app.route('/api/telemetry', methods=['POST'])
@app.route('/api/device/telemetry', methods=['POST'])
def receive_data():
    d = request.get_json(silent=True)
    if d:
        ok = monitor.update_from_dict(d)
        return jsonify({'success': ok, 'config': monitor.device_config})
    return jsonify({'success': False, 'error': 'No data'}), 400

@app.route('/api/current-data')
def get_current_data():
    return jsonify({
        'success': True,
        'data': monitor.current_data
    })

@app.route('/api/history')
def get_history():
    limit = request.args.get('limit', 50, type=int)
    history_list = list(monitor.data_history)[-limit:]
    return jsonify({
        'success': True,
        'data': history_list
    })

@app.route('/api/alerts')
def get_alerts():
    return jsonify({
        'success': True,
        'alerts': list(monitor.alerts)
    })

@app.route('/api/recommendations')
def get_recommendations():
    return jsonify({
        'success': True,
        'recommendations': list(monitor.recommendations)
    })

@app.route('/api/analytics')
def get_analytics():
    return jsonify({
        'success': True,
        'analytics': monitor.get_analytics()
    })

@app.route('/api/tariff', methods=['GET', 'POST'])
def tariff():
    if request.method == 'POST':
        d = request.get_json(silent=True) or {}
        ok = monitor.update_tariff(d)
        return jsonify({'success': ok, 'tariff': monitor.tariff})
    return jsonify({'success': True, 'tariff': monitor.tariff})

@app.route('/api/chat', methods=['POST'])
def chat():
    d = request.get_json(silent=True) or {}
    reply = monitor.assistant_reply(d.get('message', ''), d.get('location'))
    return jsonify({'success': True, 'reply': reply})

@app.route('/api/device/config', methods=['GET', 'POST'])
def device_config():
    if request.method == 'POST':
        d = request.get_json(silent=True) or {}
        ok = monitor.update_device_config(d)
        return jsonify({'success': ok, 'config': monitor.device_config})
    return jsonify({'success': True, 'config': monitor.device_config})

@app.route('/api/config')
def config_alias():
    return jsonify({'success': True, 'config': monitor.device_config})

@app.route('/api/device/commands', methods=['GET', 'POST'])
@app.route('/api/commands', methods=['GET', 'POST'])
def device_commands():
    if request.method == 'POST':
        d = request.get_json(silent=True) or {}
        cmd = monitor.queue_command(d.get('command'), d.get('value'))
        return jsonify({'success': bool(cmd), 'command': cmd,
                        'pending': len(monitor.pending_commands)})
    cmds = monitor.drain_commands(request.args.get('device_id'))
    return jsonify({
        'success': True,
        'commands': cmds,
        'config': monitor.device_config,
        'server_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    })

@app.route('/api/device/command', methods=['POST'])
@app.route('/api/command', methods=['POST'])
def device_command():
    d = request.get_json(silent=True) or {}
    cmd = monitor.queue_command(d.get('command'), d.get('value'))
    return jsonify({'success': bool(cmd), 'command': cmd,
                    'pending': len(monitor.pending_commands)})

@app.route('/api/device/ack', methods=['POST'])
def device_ack():
    d = request.get_json(silent=True) or {}
    monitor.ack_commands(d.get('ids', []))
    return jsonify({'success': True})

@app.route('/api/device/status')
def device_status():
    return jsonify({'success': True, 'device': monitor.get_device_status()})

@app.route('/api/health')
def health():
    return jsonify({
        'status': 'ok',
        'service': 'power-factor-correction',
        'version': '3.3',
        'last_data': monitor.current_data.get('timestamp', 'never'),
        'data_points': len(monitor.data_history),
        'device_id': monitor.device_id,
        'device_online': monitor.is_device_online(),
        'telemetry_count': monitor.telemetry_count,
    })

# ============================================
# MAIN EXECUTION
# ============================================
if __name__ == '__main__':
    print("="*60)
    print("   POWER FACTOR CORRECTION MONITORING SYSTEM v3.1")
    print("="*60)
    print("Developer: SIMON")
    print("------------------------------------------")
    print("🌐 Web Dashboard: http://localhost:5000")
    print("📡 ESP32 telemetry: POST /api/telemetry (alias /api/data)")
    print("⚙️  Device config:   GET/POST /api/device/config")
    print("🎮 Device commands: GET/POST /api/device/commands")
    print("📊 Device status:   GET /api/device/status")
    print("🔄 Real-time updates via WebSocket")
    print("💡 PF Correction Target: 0.95")
    print("="*60)
    print()
    
    port = int(os.environ.get('PORT', 5000))
    print("✅ System started!")
    print(f"📊 Web Dashboard: http://0.0.0.0:{port}")
    print(f"🔌 ESP32 should POST data to: http://0.0.0.0:{port}/api/data")
    print("\nPress Ctrl+C to stop\n")
    
    socketio.run(app, host='0.0.0.0', port=port, debug=False, use_reloader=False, allow_unsafe_werkzeug=True)