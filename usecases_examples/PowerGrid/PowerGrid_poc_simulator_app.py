import json
import os
import urllib.parse
from flask import Flask, jsonify, request
from flask import render_template, redirect
from flask import url_for, session, g
from flask import Response, stream_with_context, flash
from flask_socketio import SocketIO
from werkzeug.middleware.proxy_fix import ProxyFix
from app.models.Communicate import Communicate
from app.models.Simulator import (Simulator, preload_failure_forecast,
                                  failure_forecast_preload_status)
from app.models.simulation_runner import SimulationRunner
from app.models.recommendation_store import store as recommendation_store
from config.config import logging, set_pause


app = Flask(__name__, template_folder='app/templates')
app.secret_key = 'votre_clé_secrète_ici'
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
socketio = SocketIO(app, cors_allowed_origins='*')

@app.after_request
def add_cors_headers(response):
    """Allow the CAB frontend to POST applied recommendations cross-origin.

    Runs for every response, including the automatic preflight OPTIONS — without
    these headers the browser blocks the apply POST with a CORS error.
    NB: prefer routing the apply through the frontend's nginx same-origin proxy
    (/powergrid-simu/), which avoids CORS entirely; these headers only matter when
    the frontend calls this simulator directly over plain HTTP.
    """
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    return response

com = Communicate()
simu = Simulator(socketio)
runner = SimulationRunner(simu, com)

# Load the failure forecast models while nobody waits for them. With the debug
# reloader, this module also runs in the file-watcher process, which never
# serves requests: WERKZEUG_RUN_MAIN is only set in the serving process. The
# first request also triggers it, in case the app is served another way; only
# the first call starts a load.
if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
    preload_failure_forecast()


@app.before_request
def _preload_on_first_request():
    preload_failure_forecast()


@app.route('/preload_status')
def preload_status():
    """Tell the login page whether the failure forecast models are loaded."""
    return jsonify(failure_forecast_preload_status())


@app.route("/")
def index():
    """Display the home page."""
    urls = com.get_cab_server_urls()
    return render_template('index.html', urls=urls)


@app.route('/dashboard')
def dashboard():
    """Display the dashboard."""
    # Get username
    username = session.get('username', 'Invité')
    server = session.get('server', 'Null')
    # Get all messages
    messages = session.pop('message', [])
    return render_template('dashboard.html',
                           username=username,
                           server=server,
                           config=simu.config,
                           scenarios=simu.list_scenarios(),
                           com=com,
                           simulation_running=runner.is_running(),
                           messages=messages)


@app.route('/load_simulation')
def load_simulation():
    """Load the simulation."""
    if 'username' in session:
        simu.load_and_edit_config()
        # Load in the background and show the dashboard at once: a load can
        # take tens of seconds, longer than some proxies keep a request open.
        # Start waits for the load (see Simulator.run_simulator).
        simu.start_loading(com, before_load=runner.stop)
        if 'message' not in session or isinstance(session['message'], str):
            session['message'] = []
        session['message'].append(
            "Loading the simulation. If you click Start before it is ready, "
            "it will start as soon as loading is done.")
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))


@app.route('/add_server', methods=['POST'])
def add_server():
    """
    Add a new server to the configuration file.
    
    Expects a JSON with 'url' key. Returns JSON with 'success' if successful.
    """
    new_server_url = request.json.get('url')
    if new_server_url:
        # Add the new server to the configuration
        success = com.add_cab_server_url(new_server_url)
        
        if success:
            return jsonify({"success": True})
    
    return jsonify({"success": False})


@app.route('/delete_server', methods=['POST'])
def delete_server():
    """
    Delete a server from the configuration file.
    
    Expects a JSON with 'url' and 'key'. Returns JSON with 'success' status and deleted Url.
    """
    server_url = request.json.get('url')
    if server_url:
        success, deleted_url = com.delete_cab_server_url(server_url)
        return jsonify({"success": success, "deletedUrl": deleted_url})
    return jsonify({"success": False, "deletedUrl": ""})


@app.route('/login', methods=['GET', 'POST'])
def login():
    """Handle user login."""
    if request.method == 'POST':
        server = request.form['server_url']
        username = request.form['username']
        password = request.form['password']
        try:
            com.choose_a_cab_application(urllib.parse.unquote(server))
            is_authorized = com.login(username, password)
            if com.cab_url:
                if is_authorized:
                    session['username'] = username
                    session['server'] = server
                    return redirect(url_for('load_simulation'))
                else:
                    flash("Login failed. Please try again.")
            else:
                flash("Server unavailable. Please choose a different server.")
        except ConnectionRefusedError:
            flash("Server refused the connection. Please try again later.")
        except Exception as e:
            flash("An error occurred. Could not establish a connection to the server.")
        
    return redirect(url_for('index'))


@app.route('/edit_config', methods=['POST'])
def edit_config():
    """Modify the simulation configuration."""
    session.pop('message', None)
    new_params = {
        'env_seed': int(request.form['env_seed']),
        'scenario_name': request.form['scenario_name'],
        'assistant_seed': int(request.form['assistant_seed']),
    }
    simu.load_and_edit_config(new_params)
    simu.start_loading(com, before_load=runner.stop)
    if 'message' not in session or isinstance(session['message'], str):
        session['message'] = []
    session['message'].append("Loading the simulation with the new configuration.")
    return redirect(url_for('dashboard'))


@app.route('/edit_simulation_settings', methods=['POST'])
def edit_simulation_settings():
    """Modify simulation parameters."""
    session.pop('message', None)
    new_params = {
        'refresh_frequency_step': int(request.form['refresh_frequency_step']),
        'time_step_forecast': int(request.form['time_step_forecast']),
        'duration_step_forecast': int(request.form['duration_step_forecast']),
        'step_start_security_analysis': int(request.form['step_start_security_analysis']),
        'stepDuration_s': float(request.form['stepDuration_s']),
        'scenario_first_step': int(request.form['scenario_first_step']),
        'scenario_last_step': int(request.form.get('scenario_last_step') or 0),
    }
    new_tempo = int(request.form['tempo'])
    simu.load_and_edit_config(new_params)
    com.edit_parameters('Outputs.Context.tempo', new_tempo)
    simu.start_loading(com, before_load=runner.stop)
    if 'message' not in session or isinstance(session['message'], str):
        session['message'] = []
    session['message'].append("Loading the simulation with the new settings.")
    return redirect(url_for('dashboard'))




@app.route('/start_simulation', methods=['GET'])
def start_simulation():
    """Stream the simulation's messages, starting the simulation if none is running.

    The simulation runs in its own thread (see SimulationRunner): closing this
    connection does not stop it. The browser's EventSource reconnects on its
    own and sends the id of the last message it received (Last-Event-ID); the
    stream then resumes after it. A reconnection never starts a new run.
    """
    if 'username' not in session:
        return redirect(url_for('dashboard'))
    last_id = request.headers.get('Last-Event-ID')
    try:
        last_id = int(last_id) if last_id else None
    except ValueError:
        last_id = None
    if last_id is None:
        if runner.start():
            logging.info("Simulation started.")
        else:
            logging.info("Dashboard attached to the running simulation.")
    elif not runner.is_running() and not runner.has_messages_after(last_id):
        # The run is over and this connection has read everything: HTTP 204
        # tells the EventSource to stop reconnecting.
        return Response(status=204)
    response = Response(runner.stream(last_id), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Connection'] = 'keep-alive'
    response.headers['X-Accel-Buffering'] = 'no'
    return response


@app.route('/pause_simulation', methods=['POST'])
def pause_simulation():
    """Pause the simulation."""
    set_pause(True)
    return "Paused", 200


@app.route('/continue_simulation', methods=['POST'])
def continue_simulation():
    """Resume the simulation after a pause."""
    set_pause(False)
    return "Continued", 200


@app.route('/logout')
def logout():
    """Log out the user."""
    # Clear session data
    session.pop('username', None)
    session.pop('config', None)
    session.pop('act', None)
    session.pop('message', None)
    # Redirect to login page
    return redirect(url_for('index'))


@app.route('/reset_simulation', methods=['POST'])
def reset_simulation():
    """Reset the simulation."""
    simu.start_loading(com, before_load=runner.stop)
    return jsonify({"message": "Simulation stopped, reloading it"})


@app.route('/get-last-payloads')
def get_last_payloads():
    """Retrieve the latest payloads."""
    return jsonify(com.list_of_issues)


@app.route('/api/v1/recommendations', methods=['POST'])
def receive_act():
    """Receive a recommendation from InteractiveAI and store it in memory.

    The simulation loop reads it back directly from the shared store, so this
    endpoint is the single entry point for recommendations.
    """
    data = request.get_json()
    recommendation_store.set(data)
    logging.info("Recommendation received via POST from InteractiveAI: %s",
                 json.dumps(data))
    return jsonify({
        "message": "OK"
    })


@app.route('/api/v1/recommendations', methods=['GET'])
def send_act():
    """Return and clear the stored recommendation.

    Kept for external callers; the simulation loop no longer relies on this
    endpoint and reads the shared store directly instead.
    """
    act_dict = recommendation_store.pop()
    logging.info("Recommendation served via GET: %s", json.dumps(act_dict))
    return jsonify(act_dict)


if __name__ == '__main__':
    socketio.run(app, debug=True, allow_unsafe_werkzeug=True, host='0.0.0.0', port=5000)