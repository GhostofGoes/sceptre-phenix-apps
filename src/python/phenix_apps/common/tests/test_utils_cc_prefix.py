import minimega
import pytest

from phenix_apps.common import utils


class _MM:
    """A minimega client that records the cc calls that reach minimega.

    ``with_filter`` and ``command_prefix`` say whether the minimega has
    ``cc with-filter`` and the ``prefix=`` option. Like the binding, a client
    from ``cc_with_filter`` sends only the cc commands that take a filter.
    """

    def __init__(self, with_filter=True, command_prefix=True, calls=None, named=None):
        self.calls = [] if calls is None else calls
        self.with_filter = with_filter
        self.command_prefix = command_prefix
        self.named = named
        self.fail = None

    def has_cc_with_filter(self):
        return self.with_filter

    def has_cc_command_prefix(self):
        if isinstance(self.command_prefix, Exception):
            raise self.command_prefix
        return self.command_prefix

    def cc_with_filter(self, *filters):
        mm = _MM(self.with_filter, self.command_prefix, self.calls, " ".join(filters))
        mm.fail = self.fail
        return mm

    def _state_call(self, *call):
        if self.named is not None:
            raise ValueError("a client from cc_with_filter sends only cc commands")
        self.calls.append(call)

    def cc_filter(self, value):
        self._state_call("filter", value)

    def clear_cc_filter(self):
        self._state_call("clear filter")

    def cc_prefix(self, value):
        self._state_call("prefix", value)

    def clear_cc_prefix(self):
        self._state_call("clear prefix")

    def _send(self, kind, cmd):
        self.calls.append((kind, cmd, self.named))
        if self.fail is not None:
            raise self.fail
        return [{"Host": "head", "Data": 7}]

    def cc_exec(self, cmd):
        return self._send("exec", cmd)

    def cc_exec_once(self, cmd):
        return self._send("exec-once", cmd)


def test_names_the_prefix_and_the_filter_in_the_command():
    mm = _MM()

    resps = utils.mm_cc_exec_with_prefix(
        mm, "iperf=1 os=linux", "version_1a2b", "iperf3 --version", once=True
    )
    utils.mm_cc_exec_with_prefix(mm, "uuid=abc", "up", "uptime")

    # no filter and no prefix is set or cleared
    assert mm.calls == [
        ("exec-once", "prefix=version_1a2b iperf3 --version", "iperf=1 os=linux"),
        ("exec", "prefix=up uptime", "uuid=abc"),
    ]
    # the caller reads the command ID from the responses
    assert resps == [{"Host": "head", "Data": 7}]


def test_sets_the_prefix_where_minimega_lacks_the_option():
    mm = _MM(command_prefix=False)

    utils.mm_cc_exec_with_prefix(mm, "uuid=abc", "up", "uptime")

    assert mm.calls == [
        ("prefix", "up"),
        ("exec", "uptime", "uuid=abc"),
        ("clear prefix",),
    ]


def test_sets_the_filter_and_the_prefix_on_an_older_minimega():
    mm = _MM(with_filter=False, command_prefix=False)

    utils.mm_cc_exec_with_prefix(mm, "uuid=abc", "up", "uptime", once=True)

    assert mm.calls == [
        ("filter", "uuid=abc"),
        ("prefix", "up"),
        ("exec-once", "uptime", None),
        ("clear prefix",),
        ("clear filter",),
    ]


@pytest.mark.parametrize(
    "probe", [False, minimega.Error("no response"), OSError("socket closed")]
)
def test_clears_the_prefix_it_set_when_the_command_fails(probe):
    mm = _MM(command_prefix=probe)
    mm.fail = minimega.Error("no clients")

    with pytest.raises(minimega.Error, match="no clients"):
        utils.mm_cc_exec_with_prefix(mm, "uuid=abc", "up", "uptime")

    assert mm.calls == [
        ("prefix", "up"),
        ("exec", "uptime", "uuid=abc"),
        ("clear prefix",),
    ]


def test_a_binding_without_the_probe_sets_the_prefix():
    class OldBinding(_MM):
        has_cc_command_prefix = None

    mm = OldBinding()
    assert utils.mm_has_cc_command_prefix(mm) is False
    assert utils.mm_has_cc_command_prefix(_MM()) is True
    assert utils.mm_has_cc_command_prefix(_MM(command_prefix="yes")) is False


@pytest.mark.parametrize(
    "prefix",
    ["", " ", "two words", "12", "-3", "all", 'a"b', "a'b", "a#b", "$a", "a=b"],
)
def test_rejects_a_prefix_that_minimega_could_not_address(prefix):
    for mm in (_MM(), _MM(with_filter=False, command_prefix=False)):
        with pytest.raises(ValueError, match="cc prefix"):
            utils.mm_cc_exec_with_prefix(mm, "uuid=abc", prefix, "uptime")
        assert mm.calls == []


def test_rejects_a_blank_command():
    mm = _MM()
    with pytest.raises(ValueError, match="command"):
        utils.mm_cc_exec_with_prefix(mm, "uuid=abc", "up", " ")
    assert mm.calls == []
