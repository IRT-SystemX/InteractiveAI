import os
import threading
import time
from datetime import datetime, timedelta, timezone
import grid2op
from grid2op.Chronics.handlers import PerfectForecastHandler, CSVHandler
from grid2op.Agent import recoPowerlineAgent
from grid2op.Chronics import FromHandlers
from lightsim2grid import LightSimBackend
import numpy as np
import toml
import json
from pathlib import Path
import matplotlib
matplotlib.use('agg')
from app.models.Listener import Listener
from app.models.env_serialization import ReplayRecorder, build_env_identity
from app.models.failure_forecast import FailureForecastService, load_artifacts
from config.config import logging, set_pause, get_pause_status
from app.models.utils import (create_observation_image, get_alert_lines, search_chronic_num_from_name,
                   get_curent_lines_in_bad_kpi, get_curent_lines_lost,
                   get_zone_where_alarm_occured, expand_act_from_cab,
                   load_assistant, local_xd_silly, targeted_scenario_act_fixed, generate_graph_html,
                   summarize_action, verify_action_applied, format_verdict_description)

BkClass = LightSimBackend


def failure_forecast_artifact_dir(config):
    """Directory of the failure forecast artifacts, from the environment or CONFIG.toml."""
    return Path(os.environ.get(
        'FAILURE_FORECAST_ARTIFACT_DIR',
        config.get('failure_forecast_artifact_dir', 'Ressources/failure_forecast')
    ))


_preload_lock = threading.Lock()
_preload_started = False
_preload_status = {"status": "idle", "error": None}


def failure_forecast_preload_status():
    """Preload state for the login page: idle, loading, ready or failed."""
    with _preload_lock:
        return dict(_preload_status)


def preload_failure_forecast(config_path="config/CONFIG.toml"):
    """Load the failure forecast artifacts in the background.

    Unpickling the forecasters takes about 25 s. Doing it when the app starts,
    instead of on the first Connect, keeps /load_simulation short enough for
    the browser to follow its redirect to the dashboard. A Connect during the
    preload waits for it (load_artifacts holds a lock) instead of loading the
    artifacts a second time. Only the first call starts a load.
    """
    global _preload_started
    with _preload_lock:
        if _preload_started:
            return
        _preload_started = True
        _preload_status.update(status="loading", error=None)

    def _load():
        try:
            artifact_dir = failure_forecast_artifact_dir(toml.load(config_path))
            started = time.time()
            load_artifacts(artifact_dir)
            with _preload_lock:
                _preload_status.update(status="ready", error=None)
            logging.info("Failure forecast artifacts preloaded from %s in %.1f s",
                         artifact_dir, time.time() - started)
        except Exception as exc:
            logging.error("Failure forecast preload failed: %s", exc)
            with _preload_lock:
                _preload_status.update(status="failed", error=str(exc))

    threading.Thread(target=_load, name="failure-forecast-preload",
                     daemon=True).start()


class Simulator:
    """Class to manage the PowerGrid simulation environment and interactions."""

    def __init__(self, socketio):
        """
        Initialize the Simulator instance.

        Args:
            socketio: The SocketIO instance for real-time communication.
        """
        self.config = {}
        self.env = None
        self.obs = None
        self.act = None
        # Replay history published with the context, and the env it replays against.
        self.replay_recorder = ReplayRecorder()
        self.env_identity = {}
        self.listen = None
        self.local_assistant = None
        self.com = None
        self.agent_reco = None
        self.failure_forecast = None
        self.socketio = socketio
        # _load_lock serializes (re)loads. _not_loading is set only while no
        # load is running or queued (_pending_loads == 0), so the event stream
        # waits for every requested load instead of reading a half-built state.
        self._load_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_loads = 0
        self._not_loading = threading.Event()
        self._not_loading.set()

    def list_scenarios(self):
        """
        List the scenarios (chronics folders) available in the environment.

        Returns:
            list[str]: Sorted scenario names, always including the configured one.
        """
        chronics_dir = os.path.join(self.config.get('env_name', ''), 'chronics')
        try:
            names = [d for d in os.listdir(chronics_dir)
                     if os.path.isdir(os.path.join(chronics_dir, d))]
        except OSError:
            names = []
        current = self.config.get('scenario_name')
        if current and current not in names:
            names.append(current)
        return sorted(names)

    def load_and_edit_config(self, params=None):
        """
        Load and optionally edit the configuration from a TOML file.

        Args:
            params (dict, optional): New parameters to update the configuration.
        """
        config_path = "config/CONFIG.toml"
        self.config = toml.load(config_path)
        if params:
            # Update the configuration file with new parameters
            self.config.update(params)
            with open(config_path, 'w', encoding='utf-8') as config_file:
                toml.dump(self.config, config_file)

    def _begin_load(self):
        with self._pending_lock:
            self._pending_loads += 1
            self._not_loading.clear()

    def _end_load(self):
        with self._pending_lock:
            self._pending_loads -= 1
            if self._pending_loads == 0:
                self._not_loading.set()

    def is_loading(self):
        """Whether a load is running or queued."""
        return not self._not_loading.is_set()

    def _run_load(self, com, session):
        try:
            with self._load_lock:
                return self._initialize_simulation(com, session)
        finally:
            self._end_load()

    def initialize_simulation(self, com, session):
        """
        Load the simulation, one load at a time.

        A second request (e.g. a double click on Connect) waits for the
        running load instead of building the environment in parallel on the
        same Simulator.
        """
        self._begin_load()
        return self._run_load(com, session)

    def start_loading(self, com, before_load=None):
        """
        Load the simulation in a background thread and return at once.

        Loading can take tens of seconds (e.g. while the failure forecast
        models are still being preloaded after a restart). Holding the HTTP
        request open that long lets proxies drop it before the redirect to the
        dashboard arrives. The load is marked as pending before this returns,
        so a Start right after it waits for the load. before_load, if given,
        runs in the loading thread first (e.g. to stop a running simulation).
        """
        self._begin_load()

        def _load():
            try:
                if before_load is not None:
                    before_load()
                self._run_load(com, {})
            except Exception:
                logging.exception("Loading the simulation failed")

        threading.Thread(target=_load, name="simulation-load", daemon=True).start()

    def _initialize_simulation(self, com, session):
        """
        Initialize the simulation with configuration parameters.

        Args:
            com: Communication object for interacting with the environment.
            session: Flask session object for storing messages.

        Returns:
            grid2op.Action.BaseAction: Initial action for the simulation.
        """
        if 'message' not in session or not isinstance(session['message'], list):
            session['message'] = []

        forecasts_horizons = [5, 10, 15, 20, 25, 30]
        self.env = grid2op.make(self.config['env_name'],
                                backend=BkClass(),
                                data_feeding_kwargs={
                                    "gridvalueClass": FromHandlers,
                                    "gen_p_handler": CSVHandler("prod_p"),
                                    "load_p_handler": CSVHandler("load_p"),
                                    "gen_v_handler": CSVHandler("prod_v"),
                                    "load_q_handler": CSVHandler("load_q"),
                                    "h_forecast": forecasts_horizons,
                                    "gen_p_for_handler": PerfectForecastHandler(
                                        "prod_p_forecasted"),
                                    "load_p_for_handler": PerfectForecastHandler(
                                        "load_p_forecasted"),
                                    "load_q_for_handler": PerfectForecastHandler(
                                        "load_q_forecasted")})
        self.env.seed(int(self.config['env_seed']))
        id_scenario = search_chronic_num_from_name(
            self.config['scenario_name'], self.env)
        self.env.set_id(id_scenario)  # Scenario choice
        self.obs = self.env.reset()
        # Reset the replay history for this new episode.
        self.replay_recorder.reset()
        self.env_identity = build_env_identity(self.config)
        logging.info("Loaded scenario: %s \n",
                    self.env.chronics_handler.get_name())
        session['message'].append(f"Loaded scenario: {self.env.chronics_handler.get_name()}")

        artifact_dir = failure_forecast_artifact_dir(self.config)
        try:
            self.failure_forecast = FailureForecastService(artifact_dir)
            self.failure_forecast.record_observation(self.obs)
            logging.info(
                "Failure forecast artifacts loaded from %s", artifact_dir
            )
        except Exception as exc:
            self.failure_forecast = None
            logging.error("Failure forecast is unavailable: %s", exc)

        assistant_path = self.config['assistant_path']
        assistant_seed = int(self.config['assistant_seed'])
        self.local_assistant = load_assistant(
            assistant_path, assistant_seed, self.env)

        self.agent_reco = recoPowerlineAgent.RecoPowerlineAgent(
            self.env.action_space)
        act = self.agent_reco.act(self.obs, 0)

        # Update simulation parameters
        try:
            scenario_first_step = self.config['scenario_first_step']
            com.push_step = scenario_first_step
        except Exception as e:
            logging.error(e)

        logging.info("Scenario loaded.\n")
        session['message'].append("Scenario loaded.")
        self.listen = Listener(self.obs)
        return act

    def run_simulator(self, com):
        """
        Run the PowerGrid simulator.

        This function manages the main simulation loop, handling events, 
        updating observations, and interacting with the InteractiveAI system.

        Args:
            com: Communication object for interacting with the environment.

        Yields:
            str: Status updates and messages for the simulation interface.
        """
        if not self._not_loading.is_set():
            message = {
                "div": "message-container",
                "content": "The simulation is still loading. It will start as soon as it is ready."
            }
            yield f"data: {json.dumps(message)}\n\n"
            while not self._not_loading.wait(1):
                yield ": keepalive\n\n"
        if self.listen is None:
            logging.error("Start requested but no simulation is loaded.")
            message = {
                "div": "message-container",
                "content": "No simulation is loaded. Log in again to load one."
            }
            yield f"data: {json.dumps(message)}\n\n"
            return
        set_pause(False)
        paris_timezone = timezone(timedelta(hours=2))
        date = datetime.now(paris_timezone)
        # date = datetime.now(timezone.utc)
        send_tempo = com.outputs_config['Outputs']['Context']['tempo']
        step_start_security_analysis = self.config['step_start_security_analysis']
        event_resolved_trigger = True
        done = False
        silent_mode_msg_trigger = True
        step_counter = 0
        clear_parade_flag = False
        # Holds a recommendation received from InteractiveAI that is awaiting
        # confirmation that it was actually applied on the next env.step.
        pending_cab_act = None

        # Human-readable titles for each possible application verdict.
        verdict_titles = {
            "APPLIED": "Recommendation applied to the grid ✓",
            "NO_OP": "Recommendation was a do-nothing action",
            "NO_EFFECT": "Recommendation applied but grid unchanged",
            "REJECTED": "Recommendation rejected by the grid ✗",
            "OVERRIDDEN": "Recommendation overridden by scenario script ✗",
        }

        # Optional end of the run: 0 (or absent) runs until the end of the
        # scenario. The check is made at the start of each iteration, so the
        # last step is fully processed (its contexts and events sent) first.
        last_step = int(self.config.get('scenario_last_step', 0) or 0)

        while not done:
            if last_step and self.obs.current_step >= last_step:
                logging.info("Scenario last step %s reached, the simulation stops.",
                             last_step)
                message = {
                    "div": "message-container",
                    "content": f"The simulation reached its last step ({last_step}) "
                               "and stopped. Change it in the simulation settings "
                               "(0 runs until the end of the scenario)."
                }
                yield f"data: {json.dumps(message)}\n\n"
                status = {
                    "div": "status-div",
                    "content": f"Simulation ended at step {self.obs.current_step}"
                }
                yield f"data: {json.dumps(status)}\n\n"
                break
            context_date = date + timedelta(minutes=float(5))*step_counter
            img_b64_current = None
            img_b64_forecast = None

            # Correct act value at specific steps
            # to reach the target scenario
            act_fixed, _ = targeted_scenario_act_fixed(self.env, self.obs)
            cab_act_overwritten = False
            if act_fixed is not None:
                # A scripted scenario action takes precedence: if a recommendation
                # was pending, it is being discarded before reaching the grid.
                cab_act_overwritten = pending_cab_act is not None
                act = act_fixed

            # Snapshot the grid state so we can confirm whether the action that
            # is about to be applied actually takes effect.
            topo_before = self.obs.topo_vect.copy()
            line_status_before = self.obs.line_status.copy()

            # Record before applying, so the replay history stays gap-free.
            self.replay_recorder.record(act)

            # Beginning of step: observation update
            self.obs, _, done, info = self.env.step(act)
            if self.failure_forecast is not None:
                self.failure_forecast.record_observation(self.obs)

            # Confirm whether a recommendation received from InteractiveAI was
            # actually applied to the simulation on this step.
            if pending_cab_act is not None:
                verdict = verify_action_applied(pending_cab_act,
                                                topo_before,
                                                line_status_before,
                                                self.obs,
                                                info,
                                                overwritten=cab_act_overwritten)
                logging.info("InteractiveAI action application check: %s",
                             json.dumps(verdict, default=str))
                verdict_msg = {
                    "title": verdict_titles.get(verdict["status"],
                                                "Recommendation status"),
                    "description": format_verdict_description(verdict),
                }
                yield (f"data: {{\"div\": \"events-div\", \"content\": "
                       f"{json.dumps(verdict_msg)}}}\n\n")
                pending_cab_act = None

            # Clear the actions panel
            if self.obs.current_step >= self.config['scenario_first_step'] and clear_parade_flag:
                empty_message = {
                    "title": "",
                    "description": ""
                }
                yield f"data: {{\"div\": \"actions-div\", \"content\": {json.dumps(empty_message)}}}\n\n"
                clear_parade_flag = False

            if self.obs.current_step >= self.config['scenario_first_step']:
                # Update the interactive graph
                graph_html = generate_graph_html(self.env,
                                    self.obs)
                # print("Contenu du graphique:", graph_html[:200]) 
                self.socketio.emit('update_graph',
                                    {'data': graph_html})
                

            # To handle between "silent mode" and "stream simulation" (with or without InteractiveAI)
            # (The stream simulation starts at step scenario_first_step)
            if self.obs.current_step >= self.config['scenario_first_step']:
                logging.info("Simulation step: %s",
                             self.obs.current_step)
                yield (
                    f"data: {{\"div\": \"status-div\", \"content\": "
                    f"\"Simulation step: {self.obs.current_step}\"}}\n\n"
                )
            elif self.obs.current_step == self.config['scenario_first_step'] - 1:
                print("\n")
                logging.info("The simulator is now connected to InteractiveAI.\n")
                message = {
                    "div": "message-container",
                    "content": "The simulator is now connected to InteractiveAI."
                }
                yield f"data: {json.dumps(message)}\n\n"
                silent_mode_msg_trigger = False
            else:
                if silent_mode_msg_trigger:
                    logging.info('Status: Scenario running in background.\n'
                                 'The simulator will connect to InteractiveAI from step: %s',
                                 self.config['scenario_first_step'])
                    message = (
                        f"Status: Scenario running in background.\n"
                        f"The simulator will connect to InteractiveAI from step: "
                        f"{self.config['scenario_first_step']} (See configuration parameters)"
                    )
                    yield f"data: {{ \"div\": \"status-div\", \"content\": {json.dumps(message)} }}\n\n"
                    silent_mode_msg_trigger = False
                if self.obs.current_step % 50 == 0:
                    print("step",
                          self.obs.current_step, end="",
                          flush=True)
                elif self.obs.current_step % 10 == 0:
                    print(' ... ',
                          end="",
                          flush=True)
                    # time.sleep(config['stepDuration_s']/10)

            # To handle end of event card and event followup
            com.send_issues_ending_online(self.config['stepDuration_s'],
                                          context_date)

            # Forecast events checking
            obs_forecast = None
            f_env = None
            if self.obs.current_step == step_start_security_analysis:
                step_start_security_analysis = (
                    self.obs.current_step +
                    self.config['refresh_frequency_step']
                )
                # pour dans 15 min (time_step_forecast=3)
                obs_forecast, *_ = self.obs.simulate(self.env.action_space(),
                                                     self.config['time_step_forecast'])
                f_env = obs_forecast._obs_env

            # Added to send context online sequentialy
            if self.obs.current_step >= self.config['scenario_first_step']:
                context_just_sent = False
                if (self.obs.current_step == com.push_step or event_resolved_trigger) \
                        and com.cab_api_on:
                    com.push_step = self.obs.current_step + send_tempo
                    img_b64_current = create_observation_image(
                        self.env,
                        self.obs)
                    if img_b64_current:
                        com.send_context_online(self.obs,
                                                self.config['scenario_first_step'],
                                                context_date,
                                                img_b64_current,
                                                self.env_identity,
                                                self.replay_recorder)
                        event_resolved_trigger = False
                        context_just_sent = True

            if self.listen.stop_for_issue_state(self.obs,
                                                obs_forecast,
                                                f_env,
                                                self.env._opponent._lines_ids):
                # logging.info("An alarm is raised")

                # -------------------------------------------------------------------
                if "Overload" in self.listen.current_issues:
                    if self.obs.current_step >= self.config['scenario_first_step']:

                        com.push_step = self.obs.current_step + send_tempo
                        if com.cab_api_on is True and context_just_sent is False:
                            if not img_b64_current:
                                img_b64_current = create_observation_image(self.env,
                                                                           self.obs)
                            if img_b64_current:
                                com.send_context_online(self.obs,
                                                        self.config['scenario_first_step'],
                                                        context_date,
                                                        img_b64_current,
                                                        self.env_identity,
                                                        self.replay_recorder)
                                context_just_sent = True

                        logging.info("Status: Overload detected on the network")
                        message = {
                            "div": "message-container",
                            "content": "Status: Overload detected on the network"
                        }
                        yield f"data: {json.dumps(message)}\n\n"
                        yield (
                            f"data: {{\"div\": \"events-div\", \"content\": {{ \"title\": "
                            f"\"Status: Overload on line "
                            f"{get_curent_lines_in_bad_kpi(self.obs)}\" , "
                            f"\"description\": \"Overload at "
                            f"{np.round(np.float64(self.obs.rho.max()*100),decimals=1,out=None)}%\""
                            f" }}}}\n\n"
                        )

                        if not img_b64_current:
                            img_b64_current = create_observation_image(self.env,
                                                                       self.obs)
                        overloaded_line = get_curent_lines_in_bad_kpi(self.obs)
                        forecast_line = overloaded_line.rsplit(":", 1)[-1]
                        overload_response = com.send_event_online(
                            context_date,
                            self.config['scenario_first_step'],
                            self.listen.trigger_kpis(self.obs, act),
                            self.obs,
                            self.listen.current_issues,
                            img_b64_current,
                            line_name=overloaded_line,
                            case_overload=True
                        )
                        parent_event_id = None
                        if isinstance(overload_response, dict):
                            parent_event_id = (
                                overload_response.get("id_event")
                                or overload_response.get("id")
                            )
                        if parent_event_id and self.failure_forecast is not None:
                            try:
                                forecasts = self.failure_forecast.predict_many(
                                    self.env,
                                    self.obs
                                )
                                com.send_failure_forecast_event(
                                    context_date,
                                    self.config['scenario_first_step'],
                                    forecasts,
                                    parent_event_id,
                                    self.obs,
                                    forecast_line,
                                    img_b64_current
                                )
                                logging.info(
                                    "Failure forecasts triggered by line %s: %s",
                                    overloaded_line,
                                    forecasts
                                )
                            except Exception as exc:
                                logging.error(
                                    "Failure forecast failed for line %s: %s",
                                    overloaded_line,
                                    exc
                                )
                        elif self.failure_forecast is not None:
                            logging.error(
                                "Failure forecast event was not sent because "
                                "the overload event ID was unavailable"
                            )
                        
                    if (self.obs.current_step < self.config['scenario_first_step']) or (com.cab_api_on is False):
                        # Use cached XD_Silly (local)
                        act = local_xd_silly(self.obs, self.local_assistant)
                        if com.cab_api_on is False:
                            logging.info("Action: %s", act)
                            parade_message = {
                                "title": "Action",
                                "description": f"{str(act)}"
                            }
                            yield f"data: {{\"div\": \"actions-div\", \"content\": {json.dumps(parade_message)}}}\n\n"
                            clear_parade_flag = True

                    else:
                        # Retrieve actions from InteractiveAI
                        yield from com.get_act_from_api()
                        act = expand_act_from_cab(self.env, com.act_dict)
                        act_summary = summarize_action(act)
                        logging.info("Action received from InteractiveAI: %s",
                                     json.dumps(act_summary, default=str))
                        # Flag this action so the next env.step can confirm it
                        # was actually applied to the grid.
                        pending_cab_act = {
                            "step_issued": int(self.obs.current_step),
                            "summary": act_summary,
                        }
                        parade_message = {
                                "title": "Action",
                                "description": f"{str(act)}"
                            }
                        yield f"data: {{\"div\": \"actions-div\", \"content\": {json.dumps(parade_message)}}}\n\n"
                        clear_parade_flag = True

                    event_resolved_trigger = True

                if "Assistant raised an alarm" in self.listen.current_issues:
                    if self.obs.current_step >= self.config['scenario_first_step']:

                        com.push_step = self.obs.current_step + send_tempo
                        if com.cab_api_on is True and context_just_sent is False:
                            if not img_b64_current:
                                img_b64_current = create_observation_image(self.env,
                                                                           self.obs)
                            if img_b64_current:
                                com.send_context_online(self.obs,
                                                        self.config['scenario_first_step'],
                                                        context_date,
                                                        img_b64_current,
                                                        self.env_identity,
                                                        self.replay_recorder)
                                context_just_sent = True

                        logging.info("Status: AI agent raised an alarm")
                        yield (
                            "data: {\"div\": \"events-div\", \"content\": "
                            "{ \"title\": \"Status: AI agent raised an alert\", "
                            "\"description\": \"\" } }\n\n"
                        )

                        if not img_b64_current:
                            img_b64_current = create_observation_image(self.env,
                                                                       self.obs)
                        com.send_event_online(context_date,
                                              self.config['scenario_first_step'],
                                              self.listen.trigger_kpis(self.obs, act),
                                              self.obs,
                                              self.listen.current_issues,
                                              img_b64_current,
                                              zone=get_zone_where_alarm_occured(
                                                  self.obs),
                                              case_assist_alarm=True)
                        event_resolved_trigger = True

                if "Assistant raised an alert" in self.listen.current_issues:
                    if self.obs.current_step >= self.config['scenario_first_step']:

                        com.push_step = self.obs.current_step + send_tempo
                        if com.cab_api_on is True and context_just_sent is False:
                            if not img_b64_current:
                                img_b64_current = create_observation_image(self.env,
                                                                           self.obs)
                            if img_b64_current:
                                com.send_context_online(self.obs,
                                                        self.config['scenario_first_step'],
                                                        context_date,
                                                        img_b64_current,
                                                        self.env_identity,
                                                        self.replay_recorder)
                                context_just_sent = True

                        logging.info("Status: AI agent raised an alert")
                        yield (
                            "data: {\"div\": \"events-div\", \"content\": "
                            "{ \"title\": \"Status: AI agent raised an alert\", "
                            "\"description\": \"\" } }\n\n"
                        )

                        if not img_b64_current:
                            img_b64_current = create_observation_image(self.env,
                                                                       self.obs)
                        com.send_event_online(context_date,
                                              self.config['scenario_first_step'],
                                              self.listen.trigger_kpis(self.obs, act),
                                              self.obs,
                                              self.listen.current_issues,
                                              img_b64_current,
                                              line=get_alert_lines(self.obs),
                                              case_assist_alert=True)
                        event_resolved_trigger = True

                if "Anticipation N-1" in self.listen.current_issues:
                    if self.obs.current_step >= self.config['scenario_first_step']:
                        com.push_step = self.obs.current_step + send_tempo
                        if com.cab_api_on is True and context_just_sent is False:
                            if not img_b64_current:
                                img_b64_current = create_observation_image(self.env,
                                                                           self.obs)
                            if img_b64_current:
                                com.send_context_online(self.obs,
                                                        self.config['scenario_first_step'],
                                                        context_date,
                                                        img_b64_current,
                                                        self.env_identity,
                                                        self.replay_recorder)
                                context_just_sent = True

                        logging.info(
                            "Status: N-1 anticipation event detected")
                        message = {
                            "div": "message-container",
                            "content": "Status: N-1 anticipation event detected"
                        }
                        yield f"data: {json.dumps(message)}\n\n"

                        for x in self.listen.anticipation:
                            logging.info(
                                "N-1 anticipation event for line loss: %s", x)
                            yield (
                                f"data: {{\"div\": \"events-div\", \"content\": "
                                f"{{ \"title\": \"N-1 anticipation event: risk of line loss\", "
                                f"\"description\": \"{x}\"}} }}\n\n"
                            )

                            n_1_line_name = x[0].split(":")[-1]
                            n_1_line_id = self.obs.name_line.tolist().index(n_1_line_name)
                            obs_forecast_n_1, *_ = self.obs.simulate(self.env.action_space({"set_line_status":[(n_1_line_id,-1)]}), self.config['time_step_forecast'])
                            img_b64_forecast = create_observation_image(obs_forecast_n_1._obs_env,
                                                                        obs_forecast_n_1)
                            com.send_event_online(context_date,
                                                  self.config['scenario_first_step'],
                                                  self.listen.trigger_kpis(
                                                      self.obs,
                                                      self.env.action_space()),
                                                  obs_forecast,
                                                  self.listen.current_issues,
                                                  img_b64_forecast,
                                                  line=x,
                                                  duration=self.config['duration_step_forecast'],
                                                  case_anticip=True)
                        event_resolved_trigger = True
                        obs_forecast = None

                if "Line lost" in self.listen.current_issues:
                    if self.obs.current_step >= self.config['scenario_first_step']:

                        com.push_step = self.obs.current_step + send_tempo
                        if com.cab_api_on is True and context_just_sent is False:
                            if not img_b64_current:
                                img_b64_current = create_observation_image(self.env,
                                                                           self.obs)
                            if img_b64_current:
                                com.send_context_online(self.obs,
                                                        self.config['scenario_first_step'],
                                                        context_date,
                                                        img_b64_current,
                                                        self.env_identity,
                                                        self.replay_recorder)
                                context_just_sent = True

                        logging.info("Status: Line loss detected: %s",
                                     get_curent_lines_lost(self.obs))

                        logging.info(
                            "Status: Line lost event detected")
                        message = {
                            "div": "message-container",
                            "content": "Status: Line loss detected"
                        }
                        yield f"data: {json.dumps(message)}\n\n"
                        yield (
                            f"data: {{\"div\": \"events-div\", \"content\": "
                            f"{{ \"title\": \"Status: Line loss detected\" , "
                            f"\"description\": \"{get_curent_lines_lost(self.obs)}\" }}}}\n\n"
                        )

                        if not img_b64_current:
                            img_b64_current = create_observation_image(self.env,
                                                                       self.obs)
                        com.send_event_online(context_date,
                                              self.config['scenario_first_step'],
                                              self.listen.trigger_kpis(
                                                  self.obs, act),
                                              self.obs,
                                              self.listen.current_issues,
                                              img_b64_current,
                                              line_name=get_curent_lines_lost(
                                                  self.obs),
                                              case_line_lost=True)
                        event_resolved_trigger = True
                # --------------------------------------------------------------------

            # To reconnect lines in the grid any time this agent detect a line disconnection.
            # (This act is ovewriten in case of Oveload and XD_Silly intervene)
            if act == self.env.action_space({}):
                act = self.agent_reco.act(self.obs, 0)
                # print("Recopowerline acted. \n")

            # To handle simulator speed
            if self.obs.current_step >= self.config['scenario_first_step']:
                step_counter = step_counter + 1
                time.sleep(self.config['stepDuration_s'])
                while get_pause_status():
                    yield ": keepalive\n\n"
                    time.sleep(1)
