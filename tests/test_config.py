import pytest

from analysts import config
from analysts.errors import ConfigError

pytestmark = pytest.mark.unit


def test_home_comes_from_the_environment(temp_home):
    assert config.analysts_home() == temp_home


def test_default_home_is_dot_analysts(monkeypatch):
    monkeypatch.delenv("ANALYSTS_HOME")
    assert config.analysts_home().name == ".analysts"


def test_instance_paths_and_secrets(temp_home):
    inst = config.get_instance("paper")
    assert inst.db_path == temp_home / "instances" / "paper" / "analysts.db"
    assert inst.token_file("datafeeder") == temp_home / "secrets" / "datafeeder.token"
    with pytest.raises(ConfigError):
        inst.token_file("../etc")


@pytest.mark.parametrize("bad", ["Up", "a/b", "..", "x" * 21, "1a"])
def test_bad_instance_names_are_refused(bad):
    with pytest.raises(ConfigError):
        config.get_instance(bad)


def test_service_urls_follow_the_siblings_ports_and_live_offset(monkeypatch):
    assert config.get_instance("default").service_url("newsfeeder") == "http://127.0.0.1:8701"
    assert config.get_instance("default").service_url("datafeeder") == "http://127.0.0.1:8703"
    assert config.get_instance("default").service_url("eventhub") == "http://127.0.0.1:8714"
    assert config.get_instance("live").service_url("datafeeder") == "http://127.0.0.1:8803"
    monkeypatch.setenv("DATAFEEDER_PORT", "9000")
    assert config.get_instance("default").service_url("datafeeder") == "http://127.0.0.1:9000"
    with pytest.raises(ConfigError):
        config.get_instance("default").service_url("registrar")


def test_notes_live_in_a_user_owned_folder_outside_the_instance(temp_home):
    assert config.get_instance("paper").notes_dir == temp_home / "notes"
