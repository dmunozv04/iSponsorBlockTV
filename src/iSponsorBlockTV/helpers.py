import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from signal import SIGINT, SIGTERM, signal

import rich_click as click
from appdirs import user_data_dir

from . import config_setup, main, setup_wizard
from .constants import config_file_blacklist_keys, github_wiki_base_url, SponsorBlock_api


class Device:
    def __init__(self, args_dict):
        self.screen_id = ""
        self.offset = 0
        self.__load(args_dict)
        self.__validate()

    def __load(self, args_dict):
        for i in args_dict:
            setattr(self, i, args_dict[i])
        # Change offset to seconds (from milliseconds)
        self.offset = self.offset / 1000

    def __validate(self):
        if not self.screen_id:
            raise ValueError("No screen id found")
        if len(self.screen_id) == 26:
            logging.getLogger().warning(
                "The screen id %s is 26 characters long, which is the old format.YouTube is "
                "revoking the old format screen ids; it's likely that this device has stopped "
                "working or will stop working soon. Pair the device again to get the new id. "
                "Please read this for more information on how to do so and what this means: "
                f"{github_wiki_base_url}/new-screen-ID-format",
                self.screen_id,
            )


class Config:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.config_file = data_dir + "/config.json"

        self.devices = []
        self.apikey = ""
        self.skip_categories = None  # None = absent from config; [] = explicitly empty
        self.channel_whitelist = []
        self.skip_count_tracking = True
        self.mute_ads = False
        self.skip_ads = False
        self.minimum_skip_length = 1
        self.auto_play = True
        self.join_name = "iSponsorBlockTV"
        self.use_proxy = False
        self.sponsorblock_api_url = SponsorBlock_api
        self.__load()

    def validate(self):
        if hasattr(self, "atvs"):
            print(
                (
                    "The atvs config option is deprecated and has stopped working."
                    " Please read this for more information "
                    "on how to upgrade to V2:\n"
                    f"{github_wiki_base_url}/Migrate-from-V1-to-V2"
                ),
            )
            print("Exiting in 10 seconds...")
            time.sleep(10)
            sys.exit()
        if not self.devices:
            print("No devices found, please add at least one device")
            return False
        self.devices = [Device(i) for i in self.devices]
        if not self.apikey and self.channel_whitelist:
            raise ValueError("No youtube API key found and channel whitelist is not empty")
        if self.skip_categories is None:
            self.skip_categories = ["sponsor"]
            print("No categories found, using default: sponsor")
        return True

    def __load(self):
        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                config = json.load(f)
                for i in config:
                    if i not in config_file_blacklist_keys:
                        setattr(self, i, config[i])
        except FileNotFoundError:
            print(
                f"No config file found, using defaults. Config will be saved to {self.config_file}"
            )
            # Create data directory if it doesn't exist (if we're not running in docker)
            if not os.path.exists(self.data_dir):
                if not os.getenv("iSPBTV_docker"):
                    print("Creating data directory")
                    os.makedirs(self.data_dir)
                else:  # Running in docker without mounting the data dir
                    print(
                        "Running in docker without mounting the data dir, check the"
                        " wiki for more information: "
                        f"{github_wiki_base_url}/Installation#Docker"
                    )
                    print(
                        ("This image has recently been updated to v2, and requires changes."),
                        ("Please read this for more information on how to upgrade to V2:"),
                        f"{github_wiki_base_url}/Migrate-from-V1-to-V2",
                    )
                    print("Exiting in 10 seconds...")
                    time.sleep(10)
                    sys.exit()
            else:
                print("Blank config file created")

    def save(self):
        with open(self.config_file, "w", encoding="utf-8") as f:
            config_dict = self.__dict__
            # Don't save the config file name
            config_file = self.config_file
            data_dir = self.data_dir
            del config_dict["config_file"]
            del config_dict["data_dir"]
            json.dump(config_dict, f, indent=4)
            self.config_file = config_file
            self.data_dir = data_dir

    def __eq__(self, other):
        if isinstance(other, Config):
            return self.__dict__ == other.__dict__
        return False

    def __hash__(self):
        return hash(tuple(sorted(self.items())))


@click.group(invoke_without_command=True)
@click.option(
    "--data",
    "-d",
    default=lambda: os.getenv("iSPBTV_data_dir") or user_data_dir("iSponsorBlockTV", "dmunozv04"),
    help="data directory",
)
@click.option("--debug", is_flag=True, help="debug mode")
@click.option("--http-tracing", is_flag=True, help="Enable HTTP request/response tracing")
# legacy commands as arguments
@click.option("--setup", is_flag=True, help="Setup the program graphically", hidden=True)
@click.option(
    "--setup-cli",
    is_flag=True,
    help="Setup the program in the command line",
    hidden=True,
)
@click.pass_context
def cli(ctx, data, debug, http_tracing, setup, setup_cli):
    """iSponsorblockTV"""
    ctx.ensure_object(dict)
    ctx.obj["data_dir"] = data
    ctx.obj["debug"] = debug
    ctx.obj["http_tracing"] = http_tracing

    logger = logging.getLogger()
    ctx.obj["logger"] = logger
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logger.addHandler(sh)

    if debug:
        logger.setLevel(logging.DEBUG)
    else:
        logger.setLevel(logging.INFO)

    if ctx.invoked_subcommand is None:
        if setup:
            ctx.invoke(setup_command)
        elif setup_cli:
            ctx.invoke(setup_cli_command)
        else:
            ctx.invoke(start)


@cli.command(name="setup")
@click.pass_context
def setup_command(ctx):
    """Setup the program graphically"""
    config = Config(ctx.obj["data_dir"])
    config_path = config.config_file
    before_mtime_ns = None
    try:
        before_mtime_ns = os.stat(config_path).st_mtime_ns
    except FileNotFoundError:
        pass
    setup_wizard.main(config)
    after_mtime_ns = None
    try:
        after_mtime_ns = os.stat(config_path).st_mtime_ns
    except FileNotFoundError:
        pass
    if after_mtime_ns is None:
        print(f"No config file was saved to {config_path}")
    elif before_mtime_ns is None or after_mtime_ns != before_mtime_ns:
        print(f"Config saved to {config_path}")
    else:
        print(f"Config unchanged at {config_path}")
    sys.exit()


@cli.command(name="setup-cli")
@click.pass_context
def setup_cli_command(ctx):
    """Setup the program in the command line"""
    config = Config(ctx.obj["data_dir"])
    config_setup.main(config, ctx.obj["debug"])


def _config_file_stat(config_file: str) -> tuple[int, int] | None:
    try:
        st = os.stat(config_file)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _try_load_config(data_dir: str) -> tuple[Config | None, str | None, bool]:
    """Attempt to load and validate Config from data_dir."""
    try:
        new_config = Config(data_dir)
    except (json.JSONDecodeError, OSError, TypeError, IndexError) as err:
        return None, f"Waiting for valid config file ({err})", False

    if not new_config.devices:
        return None, None, True

    try:
        if new_config.validate():
            return new_config, None, True
    except (ValueError, TypeError) as err:
        return None, f"Invalid configuration: {err}", True

    return None, None, True


@contextmanager
def _stop_signal_handlers(stop_event: threading.Event):
    """Temporarily route SIGTERM and SIGINT to stop_event on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _handle_stop(*_):
        stop_event.set()

    previous = []
    try:
        for sig in (SIGTERM, SIGINT):
            previous.append((sig, signal(sig, _handle_stop)))
        yield
    finally:
        for sig, handler in previous:
            signal(sig, handler)


def _wait_for_config(
    config: Config,
    poll_interval: float = 5.0,
    stop_event: threading.Event | None = None,
) -> Config | None:
    """Wait until config_file contains a valid configuration with at least one device."""
    stop_event = stop_event or threading.Event()
    last_checked_stat = None
    last_error = None

    with _stop_signal_handlers(stop_event):
        print(
            f"Waiting for devices to be configured in {config.config_file} "
            "(run with --setup or --setup-cli)...",
            flush=True,
        )

        while not stop_event.wait(poll_interval):
            current_stat = _config_file_stat(config.config_file)
            if current_stat is None:
                last_checked_stat = None
                last_error = None
                continue
            if current_stat == last_checked_stat:
                continue

            new_config, err_msg, cache_stat = _try_load_config(config.data_dir)
            if new_config is not None:
                if stop_event.is_set():
                    return None
                print("Configuration loaded, starting...", flush=True)
                return new_config

            if err_msg and err_msg != last_error:
                print(err_msg, flush=True)
            last_error = err_msg
            if cache_stat:
                last_checked_stat = current_stat
    return None


@cli.command()
@click.pass_context
def start(ctx):
    """Start the main program"""
    config = Config(ctx.obj["data_dir"])
    if not config.validate():
        config = _wait_for_config(config)
        if config is None:
            return
    main.main(config, ctx.obj["debug"], ctx.obj["http_tracing"])


# Create fake "self" group to show pyapp options in help menu
# Subcommands remove, restore, update
pyapp_group = click.RichGroup("self", help="pyapp options (update, remove, restore)")
pyapp_group.add_command(
    click.RichCommand("update", help="Update the package to the latest version")
)
pyapp_group.add_command(
    click.Command("remove", help="Remove the package, wiping the installation but not the data")
)
pyapp_group.add_command(
    click.RichCommand(
        "restore", help="Restore the package to its original state by reinstalling it"
    )
)
if os.getenv("PYAPP"):
    cli.add_command(pyapp_group)


def app_start():
    cli(obj={})
