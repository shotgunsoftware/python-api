#!/usr/bin/env python
"""
-----------------------------------------------------------------------------
Copyright (c) 2009-2019, Shotgun Software Inc.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

 - Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

 - Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

 - Neither the name of the Shotgun Software Inc nor the names of its
   contributors may be used to endorse or promote products derived from this
   software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""

from __future__ import annotations  # Required for compatibility with Python 3.7

import base64
import copy
import datetime
import json
import http.client  # Used for secure file upload
import http.cookiejar  # used for attachment upload
import io
import logging
import mimetypes
import os
import re
import shutil  # used for attachment download
import socket  # used to configure TCP keepalive
import ssl
import stat  # used for attachment upload
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid  # used for attachment upload
import xml.etree.ElementTree
from typing import (
    Any,
    BinaryIO,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    TypeVar,
    Union,
)

# Import Error and ResponseError (even though they're unused in this file) since they need
# to be exposed as part of the API.
from xmlrpc.client import Error, ProtocolError, ResponseError  # noqa

from .lib.httplib2 import (
    DEFAULT_MAX_REDIRECTS,
    Http,
    HTTPConnectionWithTimeout,
    HTTPSConnectionWithTimeout,
    ProxyInfo,
    socks,
)
from .lib.sgtimezone import SgTimezone

LOG = logging.getLogger("shotgun_api3")
"""
Logging instance for shotgun_api3

Provides a logging instance where log messages are sent during execution. This instance has no
handler associated with it.

.. seealso:: :ref:`logging`
"""
LOG.setLevel(logging.WARN)

# mimetypes imported in version specific imports
mimetypes.add_type("video/webm", ".webm")  # webm and mp4 seem to be missing
mimetypes.add_type("video/mp4", ".mp4")  # from some OS/distros

SG_TIMEZONE = SgTimezone()

SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION = False


# ----------------------------------------------------------------------------
# Version
__version__ = "3.10.5"


# ----------------------------------------------------------------------------
# Types


T = TypeVar("T")

if sys.version_info < (3, 9):
    OrderItem = Dict
    GroupingItem = Dict
    BaseEntity = Dict
else:
    from typing import TypedDict

    class OrderItem(TypedDict):
        field_name: str
        direction: str

    class GroupingItem(TypedDict):
        field: str
        type: str
        direction: str

    class BaseEntity(TypedDict, total=False):
        id: int
        type: str


# ----------------------------------------------------------------------------
# Connection keepalive

# Enable OS-level TCP keepalive so the kernel can notice a peer that has gone
# away silently -- a NAT, firewall or load balancer dropping an idle session
# without sending FIN or RST -- instead of leaving a dead socket in httplib2's
# connection cache. The values below aim to detect such a drop within roughly a
# minute of idling.
#
# Keepalive is best effort only: the probe timers are not adjustable on every
# platform, and probes do not run while data is still unacknowledged. It
# complements rather than replaces _Config.max_connection_idle_secs.
KEEPALIVE_IDLE_SECS = 30
KEEPALIVE_INTERVAL_SECS = 10
KEEPALIVE_PROBE_COUNT = 3


def _set_socket_keepalive(sock) -> None:
    """
    Best-effort enabling of TCP keepalive on an already connected socket.

    :param sock: Connected socket, or SSL-wrapped socket, to configure.
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        # Nothing further to tune if the socket rejects keepalive outright.
        LOG.debug("Unable to enable TCP keepalive on socket.", exc_info=True)
        return

    # Windows exposes the timers through an ioctl rather than socket options.
    # Read via getattr so this branch stays reachable in tests on any platform.
    keepalive_vals = getattr(socket, "SIO_KEEPALIVE_VALS", None)
    if keepalive_vals is not None and hasattr(sock, "ioctl"):
        try:
            sock.ioctl(
                keepalive_vals,
                (1, KEEPALIVE_IDLE_SECS * 1000, KEEPALIVE_INTERVAL_SECS * 1000),
            )
        except OSError:
            LOG.debug("Unable to tune TCP keepalive timers.", exc_info=True)
        return

    # TCP_KEEPIDLE is the idle timer on Linux, TCP_KEEPALIVE on macOS; only one
    # of them exists on most platforms, and neither exists on some.
    for option_name, value in (
        ("TCP_KEEPIDLE", KEEPALIVE_IDLE_SECS),
        ("TCP_KEEPALIVE", KEEPALIVE_IDLE_SECS),
        ("TCP_KEEPINTVL", KEEPALIVE_INTERVAL_SECS),
        ("TCP_KEEPCNT", KEEPALIVE_PROBE_COUNT),
    ):
        option = getattr(socket, option_name, None)
        if option is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError:
            LOG.debug("Unable to set %s on socket." % option_name, exc_info=True)


class _KeepaliveConnectionMixin(http.client.HTTPConnection):
    """
    Mixin that enables TCP keepalive once the connection is established.

    Must be listed before the httplib2 connection class so that this
    ``connect()`` runs and delegates to the real one. ``self.sock`` is the
    SSL-wrapped socket for HTTPS, which delegates ``setsockopt`` to the socket
    underneath.

    Derives from ``http.client.HTTPConnection``, the common base of both
    httplib2 connection classes, so that ``super().connect()`` resolves for type
    checkers. It is never instantiated on its own.
    """

    def connect(self) -> None:
        super().connect()
        _set_socket_keepalive(self.sock)


class KeepaliveHTTPConnection(_KeepaliveConnectionMixin, HTTPConnectionWithTimeout):
    """
    httplib2 HTTP connection that enables TCP keepalive once connected.

    Passed to ``httplib2.Http.request()`` as its ``connection_type`` so that the
    bundled httplib2 does not need to be modified.
    """


class KeepaliveHTTPSConnection(_KeepaliveConnectionMixin, HTTPSConnectionWithTimeout):
    """
    httplib2 HTTPS connection that enables TCP keepalive once connected.

    Passed to ``httplib2.Http.request()`` as its ``connection_type`` so that the
    bundled httplib2 does not need to be modified.
    """


KEEPALIVE_CONNECTION_TYPES = {
    "http": KeepaliveHTTPConnection,
    "https": KeepaliveHTTPSConnection,
}


class KeepaliveHttp(Http):
    """
    httplib2 ``Http`` that routes every request through a keepalive-enabled
    connection class.

    The scheme is resolved per call rather than once at construction because
    httplib2 follows redirects by calling ``self.request()`` again, without
    forwarding the ``connection_type`` argument it was given. Overriding
    ``request()`` catches those recursive calls too, so a redirect to another
    authority -- or from http to https -- still gets keepalive. Doing it here
    also keeps the bundled httplib2 unmodified.
    """

    def request(
        self,
        uri: str,
        method: str = "GET",
        body=None,
        headers: Optional[Dict[str, Any]] = None,
        redirections: int = DEFAULT_MAX_REDIRECTS,
        connection_type=None,
    ):
        if connection_type is None:
            scheme = urllib.parse.urlsplit(uri).scheme.lower()
            # An unknown scheme is left as None so httplib2 raises its own
            # error rather than being handed a connection class it cannot use.
            connection_type = KEEPALIVE_CONNECTION_TYPES.get(scheme)
        return super().request(
            uri,
            method=method,
            body=body,
            headers=headers,
            redirections=redirections,
            connection_type=connection_type,
        )


# ----------------------------------------------------------------------------
# Errors


class ShotgunError(Exception):
    """
    Base for all Shotgun API Errors.
    """

    pass


class ShotgunFileDownloadError(ShotgunError):
    """
    Exception for file download-related errors.
    """

    pass


class ShotgunThumbnailNotReady(ShotgunError):
    """
    Exception for when trying to use a 'pending thumbnail' (aka transient thumbnail) in an operation
    """

    pass


class Fault(ShotgunError):
    """
    Exception when server-side exception detected.
    """

    pass


class AuthenticationFault(Fault):
    """
    Exception when the server side reports an error related to authentication.
    """

    pass


class MissingTwoFactorAuthenticationFault(Fault):
    """
    Exception when the server side reports an error related to missing two-factor authentication
    credentials.
    """

    pass


class UserCredentialsNotAllowedForSSOAuthenticationFault(Fault):
    """
    Exception when the server is configured to use SSO. It is not possible to use
    a username/password pair to authenticate on such server.
    """

    pass


class UserCredentialsNotAllowedForOxygenAuthenticationFault(Fault):
    """
    Exception when the server is configured to use Oxygen. It is not possible to use
    a username/password pair to authenticate on such server.
    """

    pass


# ----------------------------------------------------------------------------
# API


class ServerCapabilities(object):
    """
    Container for the servers capabilities, such as version enabled features.

    .. warning::

        This class is part of the internal API and its interfaces may change at any time in
        the future. Therefore, usage of this class is discouraged.
    """

    # Minimum server version required for the custom entity config API (read, enable,
    # configure, disable). Update this single constant once the feature is rolled out
    # with the correct FlowPT version. Tests reference it too, so they stay in sync.
    CUSTOM_ENTITY_CONFIG_MIN_VERSION = (8, 91, 0)

    def __init__(self, host: str, meta: Dict[str, Any]) -> None:
        """
        ServerCapabilities.__init__

        :param str host: Host name for the server excluding protocol.
        :param dict meta: dict of meta data for the server returned from the info() api method.

        :ivar str host:
        :ivar dict server_info:
        :ivar tuple version: Simple version of the Shotgun server. ``(major, minor, rev)``
        :ivar bool is_dev: ``True`` if server is running a development version of the Shotgun
            codebase.
        """
        # Server host name
        self.host = host
        self.server_info = meta

        # Version from server is major.minor.rev or major.minor.rev."Dev"
        # Store version as tuple and check dev flag
        try:
            self.version = meta.get("version", None)
        except AttributeError:
            self.version = None
        if not self.version:
            raise ShotgunError(
                "The Flow Production Tracking Server didn't respond with a version number. "
                "This may be because you are running an older version of "
                "Flow Production Tracking against a more recent version of the Flow Production Tracking API. "
                "For more information, please contact the Autodesk support."
            )

        if len(self.version) > 3 and self.version[3] == "Dev":
            self.is_dev = True
        else:
            self.is_dev = False

        self.version = tuple(self.version[:3])
        self._ensure_json_supported()

    def _ensure_support(self, feature: Dict[str, Any], raise_hell: bool = True) -> bool:
        """
        Checks the server version supports a given feature, raises an exception if it does not.

        :param dict feature: dict where **version** key contains a 3 integer tuple indicating the
            supported server version and **label** key contains a human-readable label str::

                { 'version': (5, 4, 4), 'label': 'project parameter }
        :param bool raise_hell: Whether to raise an exception if the feature is not supported.
            Defaults to ``True``
        :raises: :class:`ShotgunError` if the current server version does not support ``feature``
        """

        if not self.version or self.version < feature["version"]:
            if raise_hell:
                raise ShotgunError(
                    "%s requires server version %s or higher, "
                    "server is %s"
                    % (
                        feature["label"],
                        _version_str(feature["version"]),
                        _version_str(self.version),
                    )
                )
            return False
        else:
            return True

    def _ensure_json_supported(self) -> None:
        """
        Ensures server has support for JSON API endpoint added in v2.4.0.
        """
        self._ensure_support({"version": (2, 4, 0), "label": "JSON API"})

    def ensure_include_archived_projects(self) -> None:
        """
        Ensures server has support for archived Projects feature added in v5.3.14.
        """
        self._ensure_support(
            {"version": (5, 3, 14), "label": "include_archived_projects parameter"}
        )

    def ensure_per_project_customization(self) -> bool:
        """
        Ensures server has support for per-project customization feature added in v5.4.4.
        """
        return self._ensure_support(
            {"version": (5, 4, 4), "label": "project parameter"}, True
        )

    def ensure_support_for_additional_filter_presets(self) -> bool:
        """
        Ensures server has support for additional filter presets feature added in v7.0.0.
        """
        return self._ensure_support(
            {"version": (7, 0, 0), "label": "additional_filter_presets parameter"}, True
        )

    def ensure_user_following_support(self) -> bool:
        """
        Ensures server has support for listing items a user is following, added in v7.0.12.
        """
        return self._ensure_support(
            {"version": (7, 0, 12), "label": "user_following parameter"}, True
        )

    def ensure_paging_info_without_counts_support(self) -> bool:
        """
        Ensures server has support for optimized pagination, added in v7.4.0.
        """
        return self._ensure_support(
            {"version": (7, 4, 0), "label": "optimized pagination"}, False
        )

    def ensure_return_image_urls_support(self) -> bool:
        """
        Ensures server has support for returning thumbnail URLs without additional round-trips, added in v3.3.0.
        """
        return self._ensure_support(
            {"version": (3, 3, 0), "label": "return thumbnail URLs"}, False
        )

    def ensure_custom_entity_config_support(self) -> None:
        """
        Ensures server has support for the custom entity config API (read, enable, configure, disable), added in v8.91.0.
        """
        self._ensure_support(
            {
                "version": self.CUSTOM_ENTITY_CONFIG_MIN_VERSION,
                "label": "custom entity config API",
            }
        )

    def __str__(self) -> str:
        return "ServerCapabilities: host %s, version %s, is_dev %s" % (
            self.host,
            self.version,
            self.is_dev,
        )


class ClientCapabilities(object):
    """
    Container for the client capabilities.

    .. warning::

        This class is part of the internal API and its interfaces may change at any time in
        the future. Therefore, usage of this class is discouraged.

    :ivar str platform: The current client platform. Valid values are ``mac``, ``linux``,
        ``windows``, or ``None`` (if the current platform couldn't be determined).
    :ivar str local_path_field: The PTR field used for local file paths. This is calculated using
        the value of ``platform``. Ex. ``local_path_mac``.
    :ivar str py_version: Simple version of Python executable as a string. Eg. ``3.9``.
    :ivar str ssl_version: Version of OpenSSL installed. Eg. ``OpenSSL 1.0.2g  1 Mar 2016``.
    """

    def __init__(self):
        system = sys.platform.lower()

        if system == "darwin":
            self.platform = "mac"
        elif system.startswith("linux"):
            self.platform = "linux"
        elif system == "win32":
            self.platform = "windows"
        else:
            self.platform = None

        if self.platform:
            self.local_path_field = "local_path_%s" % (self.platform)
        else:
            self.local_path_field = None

        self.py_version = ".".join(str(x) for x in sys.version_info[:2])
        self.ssl_version = ssl.OPENSSL_VERSION

    def __str__(self):
        return (
            "ClientCapabilities: platform %s, local_path_field %s, "
            "py_verison %s, ssl version %s"
            % (self.platform, self.local_path_field, self.py_version, self.ssl_version)
        )


class _Config(object):
    """
    Container for the client configuration.
    """

    def __init__(self, sg: "Shotgun"):
        """
        :param sg: Shotgun connection.
        """
        self._sg = sg
        self.max_rpc_attempts = 3
        # rpc_attempt_interval stores the number of milliseconds to wait between
        # request retries.  By default, this will be 3000 milliseconds. You can
        # override this by setting this property on the config like so:
        #
        #      sg = Shotgun(site_name, script_name, script_key)
        #      sg.config.rpc_attempt_interval = 1000 # adjusting default interval
        #
        # Or by setting the ``SHOTGUN_API_RETRY_INTERVAL`` environment variable.
        # In the case that the environment variable is already set, setting the
        # property on the config will override it.
        self.rpc_attempt_interval = 3000
        # From http://docs.python.org/2.6/library/httplib.html:
        # If the optional timeout parameter is given, blocking operations
        # (like connection attempts) will timeout after that many seconds
        # (if it is not given, the global default timeout setting is used)
        self.timeout_secs: Optional[float] = None
        # max_connection_idle_secs bounds how long a cached HTTP(S) connection
        # may sit idle before it is closed and recreated rather than reused. A
        # NAT, firewall or load balancer along the path can silently drop an
        # idle TCP session without sending FIN or RST; reusing such a socket
        # blocks in getresponse() until the socket timeout expires. 60 seconds
        # sits below the idle timeouts commonly configured on that hardware.
        # Set to 0 (or None) to reuse connections regardless of idle time,
        # restoring the behaviour of releases before this one.
        #
        #      sg = Shotgun(site_name, script_name, script_key)
        #      sg.config.max_connection_idle_secs = 30
        #
        # Or by setting the ``SHOTGUN_API_MAX_CONNECTION_IDLE`` environment
        # variable. In the case that the environment variable is already set,
        # setting the property on the config will override it.
        self.max_connection_idle_secs: Optional[float] = 60
        self.api_ver = "api3"
        self.convert_datetimes_to_utc = True
        self._records_per_page: Optional[int] = None
        self.api_key: Optional[str] = None
        self.script_name: Optional[str] = None
        self.user_login: Optional[str] = None
        self.user_password: Optional[str] = None
        self.auth_token: Optional[str] = None
        self.sudo_as_login: Optional[str] = None
        # Authentication parameters to be folded into final auth_params dict
        self.extra_auth_params: Optional[Dict[str, Any]] = None
        # uuid as a string
        self.session_uuid: Optional[str] = None
        self.scheme: Optional[str] = None
        self.server: Optional[str] = None
        self.api_path: Optional[str] = None
        # The raw_http_proxy reflects the exact string passed in
        # to the Shotgun constructor. This can be useful if you
        # need to construct a Shotgun API instance based on
        # another Shotgun API instance.
        self.raw_http_proxy: Optional[str] = None
        # if a proxy server is being used, the proxy_handler
        # below will contain a urllib2.ProxyHandler instance
        # which can be used whenever a request needs to be made.
        self.proxy_handler: Optional["urllib.request.ProxyHandler"] = None
        self.proxy_server: Optional[str] = None
        self.proxy_port = 8080
        self.proxy_user: Optional[str] = None
        self.proxy_pass: Optional[str] = None
        self.session_token: Optional[str] = None
        self.authorization: Optional[str] = None
        self.localized = False

    def set_server_params(self, base_url: str) -> None:
        """
        Set the different server related fields based on the passed in URL.

        This will impact the following attributes:

        - scheme: http or https
        - api_path: usually /api3/json
        - server: usually something.shotgunstudio.com

        :param str base_url: The server URL.

        :raises ValueError: Raised if protocol is not http or https.
        """
        self.scheme, self.server, api_base, _, _ = urllib.parse.urlsplit(base_url)
        if self.scheme not in ("http", "https"):
            raise ValueError("base_url must use http or https got '%s'" % base_url)
        self.api_path = urllib.parse.urljoin(
            urllib.parse.urljoin(api_base or "/", self.api_ver + "/"), "json"
        )

    @property
    def records_per_page(self) -> int:
        """
        The records per page value from the server.
        """
        if self._records_per_page is None:
            # Check for api_max_entities_per_page in the server info and change the record per page
            # value if it is supplied.
            self._records_per_page = (
                self._sg.server_info.get("api_max_entities_per_page") or 500
            )
        return self._records_per_page


class Shotgun(object):
    """
    Shotgun Client connection.
    """

    # reg ex from
    # http://underground.infovark.com/2008/07/22/iso-date-validation-regex/
    # Note a length check is done before checking the reg ex
    _DATE_PATTERN = re.compile(r"^(\d{4})\D?(0[1-9]|1[0-2])\D?([12]\d|0[1-9]|3[01])$")
    _DATE_TIME_PATTERN = re.compile(
        r"^(\d{4})\D?(0[1-9]|1[0-2])\D?([12]\d|0[1-9]|3[01])"
        r"(\D?([01]\d|2[0-3])\D?([0-5]\d)\D?([0-5]\d)?\D?(\d{3})?)?$"
    )

    _MULTIPART_UPLOAD_CHUNK_SIZE = 20000000
    MAX_ATTEMPTS = 3  # Retries on failure
    BACKOFF = 0.75  # Seconds to wait before retry, times the attempt number

    def __init__(
        self,
        base_url: str,
        script_name: Optional[str] = None,
        api_key: Optional[str] = None,
        convert_datetimes_to_utc: bool = True,
        http_proxy: Optional[str] = None,
        connect: bool = True,
        ca_certs: Optional[str] = None,
        login: Optional[str] = None,
        password: Optional[str] = None,
        sudo_as_login: Optional[str] = None,
        session_token: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> None:
        """
        Initializes a new instance of the Shotgun client.

        :param str base_url: http or https url of the Shotgun server. Do not include the trailing
            slash::

                https://example.shotgunstudio.com
        :param str script_name: name of the Script entity used to authenticate to the server.
            If provided, then ``api_key`` must be as well, and neither ``login`` nor ``password``
            can be provided.

            .. seealso:: :ref:`authentication`
        :param str api_key: API key for the provided ``script_name``. Used to authenticate to the
            server.  If provided, then ``script_name`` must be as well, and neither ``login`` nor
            ``password`` can be provided.

            .. seealso:: :ref:`authentication`
        :param bool convert_datetimes_to_utc: (optional) When ``True``, datetime values are converted
            from local time to UTC time before being sent to the server. Datetimes received from
            the server are then converted back to local time. When ``False`` the client should use
            UTC date time values. Default is ``True``.
        :param str http_proxy: (optional) URL for a proxy server to use for all connections. The
            expected str format is ``[username:password@]111.222.333.444[:8080]``. Examples::

                192.168.0.1
                192.168.0.1:8888
                joe:user@192.168.0.1:8888
        :param bool connect: (optional) When ``True``, as soon as the :class:`~shotgun_api3.Shotgun`
            instance is created, a connection will be made to the Shotgun server to determine the
            server capabilities and confirm this version of the client is compatible with the server
            version. This is mostly used for testing. Default is ``True``.
        :param str ca_certs: (optional) path to an external SSL certificates file. By default, the
            Shotgun API will use its own built-in certificates file which stores root certificates
            for the most common Certificate Authorities (CAs). If you are using a corporate or
            internal CA, or are packaging an application into an executable, it may be necessary to
            point to your own certificates file. You can do this by passing in the full path to the
            file via this parameter or by setting the environment variable ``SHOTGUN_API_CACERTS``.
            In the case both are set, this parameter will take precedence.
        :param str login: The user login str to use to authenticate to the server when using user-based
            authentication. If provided, then ``password`` must be as well, and neither
            ``script_name`` nor ``api_key`` can be provided.

            .. seealso:: :ref:`authentication`
        :param str password: The password str to use to authenticate to the server when using user-based
            authentication. If provided, then ``login`` must be as well and neither ``script_name``
            nor ``api_key`` can be provided.

            See :ref:`authentication` for more info.
        :param str sudo_as_login: A user login string for the user whose permissions will be applied
            to all actions. Event log entries will be generated showing this user performing all
            actions with an additional extra meta-data parameter ``sudo_actual_user`` indicating the
            script or user that is actually authenticated.
        :param str session_token: The session token to use to authenticate to the server. This
            can be used as an alternative to authenticating with a script user or regular user.
            You can retrieve the session token by running the
            :meth:`~shotgun_api3.Shotgun.get_session_token()` method.

            .. todo: Add this info to the Authentication section of the docs
        :param str auth_token: The authentication token required to authenticate to a server with
            two-factor authentication turned on. If provided, then ``login`` and ``password`` must
            be provided as well, and neither ``script_name`` nor ``api_key`` can be provided.

            .. note:: These tokens can be short lived so a session is established right away if an
                ``auth_token`` is provided. A
                :class:`~shotgun_api3.MissingTwoFactorAuthenticationFault` will be raised if the
                ``auth_token`` is invalid.
            .. todo: Add this info to the Authentication section of the docs
        """

        # verify authentication arguments
        if session_token is not None:
            if script_name is not None or api_key is not None:
                raise ValueError(
                    "cannot provide both session_token " "and script_name/api_key"
                )
            if login is not None or password is not None:
                raise ValueError(
                    "cannot provide both session_token " "and login/password"
                )

        if login is not None or password is not None:
            if script_name is not None or api_key is not None:
                raise ValueError(
                    "cannot provide both login/password " "and script_name/api_key"
                )
            if login is None:
                raise ValueError("password provided without login")
            if password is None:
                raise ValueError("login provided without password")

        if script_name is not None or api_key is not None:
            if script_name is None:
                raise ValueError("api_key provided without script_name")
            if api_key is None:
                raise ValueError("script_name provided without api_key")

        if auth_token is not None:
            if login is None or password is None:
                raise ValueError(
                    "must provide a user login and password with an auth_token"
                )

            if script_name is not None or api_key is not None:
                raise ValueError("cannot provide an auth_code with script_name/api_key")

        if not any([session_token, script_name, api_key, login, password]):
            if connect:
                raise ValueError(
                    "must provide login/password, session_token or script_name/api_key"
                )

        self.config: _Config = _Config(self)
        self.config.api_key = api_key
        self.config.script_name = script_name
        self.config.user_login = login
        self.config.user_password = password
        self.config.auth_token = auth_token
        self.config.session_token = session_token
        self.config.sudo_as_login = sudo_as_login
        self.config.convert_datetimes_to_utc = convert_datetimes_to_utc
        self.config.raw_http_proxy = http_proxy

        try:
            self.config.rpc_attempt_interval = int(
                os.environ.get("SHOTGUN_API_RETRY_INTERVAL", 3000)
            )
        except ValueError:
            retry_interval = os.environ.get("SHOTGUN_API_RETRY_INTERVAL", 3000)
            raise ValueError(
                "Invalid value '%s' found in environment variable "
                "SHOTGUN_API_RETRY_INTERVAL, must be int." % retry_interval
            )
        if self.config.rpc_attempt_interval < 0:
            raise ValueError(
                "Value of SHOTGUN_API_RETRY_INTERVAL must be positive, "
                "got '%s'." % self.config.rpc_attempt_interval
            )

        max_idle = os.environ.get("SHOTGUN_API_MAX_CONNECTION_IDLE")
        if max_idle is not None:
            try:
                self.config.max_connection_idle_secs = int(max_idle)
            except ValueError:
                raise ValueError(
                    "Invalid value '%s' found in environment variable "
                    "SHOTGUN_API_MAX_CONNECTION_IDLE, must be int." % max_idle
                )
            if self.config.max_connection_idle_secs < 0:
                raise ValueError(
                    "Value of SHOTGUN_API_MAX_CONNECTION_IDLE must be positive, "
                    "got '%s'." % self.config.max_connection_idle_secs
                )

        global SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION
        if (
            os.environ.get("SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION", "0")
            .strip()
            .lower()
            == "1"
        ):
            SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION = True

        self._connection: Optional[Http] = None
        # Monotonic timestamp of the last request that completed on
        # self._connection, used to expire connections that have gone stale
        # while idle. None means the connection has not been used yet.
        self._connection_last_used: Optional[float] = None

        self.__ca_certs = self._get_certs_file(ca_certs)

        self.base_url = (base_url or "").lower()
        self.config.set_server_params(self.base_url)

        # if the service contains user information strip it out
        # copied from the xmlrpclib which turned the user:password into
        # and auth header

        # Do NOT self._split_url(self.base_url) here, as it contains the lower
        # case version of the base_url argument. Doing so would base64.encodebytes
        # the lowercase version of the credentials.
        auth, self.config.server = self._split_url(base_url)
        if auth:
            auth = base64.encodebytes(
                urllib.parse.unquote(auth).encode("utf-8")
            ).decode("utf-8")
            self.config.authorization = "Basic " + auth.strip()

        # foo:bar@123.456.789.012:3456
        if http_proxy:
            # check if we're using authentication. Start from the end since
            # there might be @ in the user's password.
            p = http_proxy.rsplit("@", 1)
            if len(p) > 1:
                self.config.proxy_user, self.config.proxy_pass = p[0].split(":", 1)
                proxy_server = p[1]
            else:
                proxy_server = http_proxy
            proxy_netloc_list = proxy_server.split(":", 1)
            self.config.proxy_server = proxy_netloc_list[0]
            if len(proxy_netloc_list) > 1:
                try:
                    self.config.proxy_port = int(proxy_netloc_list[1])
                except ValueError:
                    raise ValueError(
                        "Invalid http_proxy address '%s'. Valid "
                        "format is '123.456.789.012' or '123.456.789.012:3456'"
                        ". If no port is specified, a default of %d will be "
                        "used." % (http_proxy, self.config.proxy_port)
                    )

            # now populate self.config.proxy_handler
            if self.config.proxy_user and self.config.proxy_pass:
                auth_string = "%s:%s@" % (
                    self.config.proxy_user,
                    self.config.proxy_pass,
                )
            else:
                auth_string = ""
            proxy_addr = "http://%s%s:%d" % (
                auth_string,
                self.config.proxy_server,
                self.config.proxy_port,
            )
            self.config.proxy_handler = urllib.request.ProxyHandler(
                {self.config.scheme: proxy_addr}
            )

        self.client_caps = ClientCapabilities()
        # this relies on self.client_caps being set first
        self.reset_user_agent()

        self._server_caps: Optional[ServerCapabilities] = None
        # test to ensure the the server supports the json API
        # call to server will only be made once and will raise error
        if connect:
            self.server_caps

        # When using auth_token in a 2FA scenario we need to switch to session-based
        # authentication because the auth token will no longer be valid after a first use.
        if self.config.auth_token is not None:
            self.config.session_token = self.get_session_token()
            self.config.user_login = None
            self.config.user_password = None
            self.config.auth_token = None

    def _split_url(self, base_url: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Extract the hostname:port and username/password/token from base_url
        sent when connect to the API.
        """
        auth = None
        results = urllib.parse.urlparse(base_url)
        server = results.hostname
        if results.port:
            server = "{}:{}".format(server, results.port)

        if results.username:
            auth = results.username

            if results.password:
                auth = "{}:{}".format(auth, results.password)

        return auth, server

    # ========================================================================
    # API Functions

    @property
    def server_info(self) -> Dict[str, Any]:
        """
        Property containing server information.

        >>> sg.server_info
        {'full_version': [6, 3, 15, 0], 'version': [6, 3, 15], ...}

        .. note::

            Beyond ``full_version`` and ``version`` which differ by the inclusion of the bugfix number,
            you should expect these values to be unsupported and for internal use only.

        :returns: dict of server information from :class:`ServerCapabilities` object
        :rtype: dict
        """
        return self.server_caps.server_info

    @property
    def server_caps(self) -> ServerCapabilities:
        """
        Property containing :class:`ServerCapabilities` object.

        >>> sg.server_caps
        <shotgun_api3.shotgun.ServerCapabilities object at 0x10120d350>

        :returns: :class:`ServerCapabilities` object that describe the server the client is
            connected to.
        :rtype: :class:`ServerCapabilities` object
        """
        if not self._server_caps or (self._server_caps.host != self.config.server):
            self._server_caps = ServerCapabilities(self.config.server, self.info())
        return self._server_caps

    def connect(self) -> None:
        """
        Connect client to the server if it is not already connected.

        .. note:: The client will automatically connect to the server on demand. You only need to
            call this function if you wish to confirm the client can connect.
        """
        self._get_connection()
        self.info()
        return

    def close(self) -> None:
        """
        Close the current connection to the server.

        If the client needs to connect again it will do so automatically.
        """
        self._close_connection()
        return

    def info(self) -> Dict[str, Any]:
        """
        Get API-related metadata from the Shotgun server.

        >>> sg.info()
        {'full_version': [8, 2, 1, 0], 'version': [8, 2, 1], 'user_authentication_method': 'default', ...}

        ::

            Token                       Value
            --------                    ---------
            full_version                An ordered array of the full Shotgun version.
                                        [major, minor, patch, hotfix]
            version                     An ordered array of the Shotgun version.
                                        [major, minor, patch]
            user_authentication_method  Indicates the authentication method used by Shotgun.
                                        Will be one of the following values:
                                            default: regular username/password.
                                            ldap:    username/password from the company's LDAP.
                                            saml2:   SSO used, over SAML2.

        .. note::

            Beyond the documented tokens, you should expect
            the other values to be unsupported and for internal use only.

        :returns: dict of the server metadata.
        :rtype: dict
        """
        return self._call_rpc("info", None, include_auth_params=False)

    def find_one(
        self,
        entity_type: str,
        filters: Union[List, Tuple, Dict[str, Any]],
        fields: Optional[List[str]] = None,
        order: Optional[List[OrderItem]] = None,
        filter_operator: Optional[str] = None,
        retired_only: bool = False,
        include_archived_projects: bool = True,
        additional_filter_presets: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[BaseEntity]:
        """
        Shortcut for :meth:`~shotgun_api3.Shotgun.find` with ``limit=1`` so it returns a single
        result.

            >>> sg.find_one("Asset", [["id", "is", 32]], ["id", "code", "sg_status_list"])
            {'code': 'Gopher', 'id': 32, 'sg_status_list': 'ip', 'type': 'Asset'}

        :param str entity_type: Shotgun entity type as a string to find.
        :param list filters: list of filters to apply to the query.

            .. seealso:: :ref:`filter_syntax`

        :param list fields: Optional list of fields to include in each entity record returned.
            Defaults to ``["id"]``.
        :param list order: Optional list of fields to order the results by. List has the format::

                [
                    {'field_name':'foo', 'direction':'asc'},
                    {'field_name':'bar', 'direction':'desc'}
                ]

            Defaults to sorting by ``id`` in ascending order.
        :param str filter_operator: Operator to apply to the filters. Supported values are ``"all"``
            and ``"any"``. These are just another way of defining if the query is an AND or OR
            query. Defaults to ``"all"``.
        :param bool retired_only: Optional boolean when ``True`` will return only entities that have
            been retired. Defaults to ``False`` which returns only entities which have not been
            retired. There is no option to return both retired and non-retired entities in the
            same query.
        :param bool include_archived_projects: Optional boolean flag to include entities whose projects
            have been archived. Defaults to ``True``.
        :param list additional_filter_presets: Optional list of presets to further filter the result
            set, list has the form::

                [{
                    "preset_name": <preset_name>,
                    <optional_param1>: <optional_value1>,
                    ...
                }]

            Note that these filters are ANDed together and ANDed with the 'filter'
            argument.

            For details on supported presets and the format of this parameter see
            :ref:`additional_filter_presets`
        :returns: Dictionary representing a single matching entity with the requested fields,
            and the defaults ``"id"`` and ``"type"`` which are always included.

            .. seealso:: :ref:`entity-fields`

        :rtype: dict
        """

        results = self.find(
            entity_type,
            filters,
            fields,
            order,
            filter_operator,
            1,
            retired_only,
            include_archived_projects=include_archived_projects,
            additional_filter_presets=additional_filter_presets,
        )

        if results:
            return results[0]
        return None

    def find(
        self,
        entity_type: str,
        filters: Union[List, Tuple, Dict[str, Any]],
        fields: Optional[List[str]] = None,
        order: Optional[List[OrderItem]] = None,
        filter_operator: Optional[str] = None,
        limit: int = 0,
        retired_only: bool = False,
        page: int = 0,
        include_archived_projects: bool = True,
        additional_filter_presets: Optional[List[Dict[str, Any]]] = None,
    ) -> List[BaseEntity]:
        """
        Find entities matching the given filters.

            >>> # Find Character Assets in Sequence 100_FOO
            >>> # -------------
            >>> fields = ['id', 'code', 'sg_asset_type']
            >>> sequence_id = 2 # Sequence "100_FOO"
            >>> project_id = 4 # Demo Project
            >>> filters = [
            ...     ['project', 'is', {'type': 'Project', 'id': project_id}],
            ...     ['sg_asset_type', 'is', 'Character'],
            ...     ['sequences', 'is', {'type': 'Sequence', 'id': sequence_id}]
            ... ]
            >>> assets= sg.find("Asset",filters,fields)
            [{'code': 'Gopher', 'id': 32, 'sg_asset_type': 'Character', 'type': 'Asset'},
             {'code': 'Cow', 'id': 33, 'sg_asset_type': 'Character', 'type': 'Asset'},
             {'code': 'Bird_1', 'id': 35, 'sg_asset_type': 'Character', 'type': 'Asset'},
             {'code': 'Bird_2', 'id': 36, 'sg_asset_type': 'Character', 'type': 'Asset'},
             {'code': 'Bird_3', 'id': 37, 'sg_asset_type': 'Character', 'type': 'Asset'},
             {'code': 'Raccoon', 'id': 45, 'sg_asset_type': 'Character', 'type': 'Asset'},
             {'code': 'Wet Gopher', 'id': 149, 'sg_asset_type': 'Character', 'type': 'Asset'}]

        You can drill through single entity links to filter on fields or display linked fields.
        This is often called "deep linking" or using "dot notation".

            .. seealso:: :ref:`filter_syntax`

            >>> # Find Versions created by Tasks in the Animation Pipeline Step
            >>> # -------------
            >>> fields = ['id', 'code']
            >>> pipeline_step_id = 2 # Animation Step ID
            >>> project_id = 4 # Demo Project
            >>> # you can drill through single-entity link fields
            >>> filters = [
            ...     ['project','is', {'type': 'Project','id': project_id}],
            ...     ['sg_task.Task.step.Step.id', 'is', pipeline_step_id]
            >>> ]
            >>> sg.find("Version", filters, fields)
            [{'code': 'scene_010_anim_v001', 'id': 42, 'type': 'Version'},
             {'code': 'scene_010_anim_v002', 'id': 134, 'type': 'Version'},
             {'code': 'bird_v001', 'id': 137, 'type': 'Version'},
             {'code': 'birdAltBlue_v002', 'id': 236, 'type': 'Version'}]

        :param str entity_type: Shotgun entity type to find.
        :param list filters: list of filters to apply to the query.

            .. seealso:: :ref:`filter_syntax`, :ref:`combining-related-queries`

        :param list fields: Optional list of fields to include in each entity record returned.
            Defaults to ``["id"]``.

            .. seealso:: :ref:`combining-related-queries`

        :param list order: Optional list of dictionaries defining how to order the results of the
            query. Each dictionary contains the ``field_name`` to order by and  the ``direction``
            to sort::

                [
                    {'field_name':'foo', 'direction':'asc'},
                    {'field_name':'bar', 'direction':'desc'}
                ]

            Defaults to sorting by ``id`` in ascending order.
        :param str filter_operator: Operator to apply to the filters. Supported values are ``"all"``
            and ``"any"``. These are just another way of defining if the query is an AND or OR
            query. Defaults to ``"all"``.
        :param int limit: Optional limit to the number of entities to return. Defaults to ``0`` which
            returns all entities that match.
        :param int page: Optional page of results to return. Use this together with the ``limit``
            parameter to control how your query results are paged. Defaults to ``0`` which returns
            all entities that match.
        :param bool retired_only: Optional boolean when ``True`` will return only entities that have
            been retired. Defaults to ``False`` which returns only entities which have not been
            retired. There is no option to return both retired and non-retired entities in the
            same query.
        :param bool include_archived_projects: Optional boolean flag to include entities whose projects
            have been archived. Defaults to ``True``.
        :param list additional_filter_presets: Optional list of presets to further filter the result
            set, list has the form::

                [{
                    "preset_name": <preset_name>,
                    <optional_param1>: <optional_value1>,
                    ...
                }]

            Note that these filters are ANDed together and ANDed with the 'filter'
            argument.

            For details on supported presets and the format of this parameter see
            :ref:`additional_filter_presets`
        :returns: list of dictionaries representing each entity with the requested fields, and the
            defaults ``"id"`` and ``"type"`` which are always included.

            .. seealso:: :ref:`entity-fields`

        :rtype: list
        """

        if not isinstance(limit, int) or limit < 0:
            raise ValueError("limit parameter must be a positive integer")

        if not isinstance(page, int) or page < 0:
            raise ValueError("page parameter must be a positive integer")

        if isinstance(filters, (list, tuple)):
            filters = _translate_filters(filters, filter_operator)
        elif filter_operator:
            # TODO: Not sure if this test is correct, replicated from prev api
            raise ShotgunError(
                "Deprecated: Use of filter_operator for find() is not valid any more."
                " See the documentation on find()"
            )

        if not include_archived_projects:
            # This defaults to True on the server (no argument is sent)
            # So we only need to check the server version if it is False
            self.server_caps.ensure_include_archived_projects()

        if additional_filter_presets:
            self.server_caps.ensure_support_for_additional_filter_presets()

        params = self._construct_read_parameters(
            entity_type,
            fields,
            filters,
            retired_only,
            order,
            include_archived_projects,
            additional_filter_presets,
        )

        if self.server_caps.ensure_return_image_urls_support():
            params["api_return_image_urls"] = True

        if self.server_caps.ensure_paging_info_without_counts_support():
            paging_info_param = "return_paging_info_without_counts"
        else:
            paging_info_param = "return_paging_info"

        params[paging_info_param] = False

        if limit and limit <= self.config.records_per_page:
            params["paging"]["entities_per_page"] = limit
            # If page isn't set and the limit doesn't require pagination,
            # then trigger the faster code path.
            if page == 0:
                page = 1

        # if page is specified, then only return the page of records requested
        if page != 0:
            params["paging"]["current_page"] = page
            records = self._call_rpc("read", params).get("entities", [])
            return self._parse_records(records)

        params[paging_info_param] = True
        records = []

        if self.server_caps.ensure_paging_info_without_counts_support():
            has_next_page = True
            while has_next_page:
                result = self._call_rpc("read", params)
                records.extend(result.get("entities"))

                if limit and len(records) >= limit:
                    records = records[:limit]
                    break

                has_next_page = result["paging_info"]["has_next_page"]
                params["paging"]["current_page"] += 1
        else:
            result = self._call_rpc("read", params)
            while result.get("entities"):
                records.extend(result.get("entities"))

                if limit and len(records) >= limit:
                    records = records[:limit]
                    break
                if len(records) == result["paging_info"]["entity_count"]:
                    break

                params["paging"]["current_page"] += 1
                result = self._call_rpc("read", params)

        return self._parse_records(records)

    def _construct_read_parameters(
        self,
        entity_type: str,
        fields: Optional[List[str]],
        filters: Dict[str, Any],
        retired_only: bool,
        order: Optional[List[Dict[str, Any]]],
        include_archived_projects: bool,
        additional_filter_presets: Optional[List[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        params["type"] = entity_type
        params["return_fields"] = fields or ["id"]
        params["filters"] = filters
        params["return_only"] = (retired_only and "retired") or "active"
        params["paging"] = {
            "entities_per_page": self.config.records_per_page,
            "current_page": 1,
        }

        if additional_filter_presets:
            params["additional_filter_presets"] = additional_filter_presets

        if include_archived_projects is False:
            # Defaults to True on the server, so only pass it if it's False
            params["include_archived_projects"] = False

        if order:
            sort_list = []
            for sort in order:
                if "column" in sort:
                    # TODO: warn about deprecation of 'column' param name
                    sort["field_name"] = sort["column"]
                sort.setdefault("direction", "asc")
                sort_list.append(
                    {"field_name": sort["field_name"], "direction": sort["direction"]}
                )
            params["sorts"] = sort_list
        return params

    def _add_project_param(
        self, params: Dict[str, Any], project_entity
    ) -> Dict[str, Any]:

        if project_entity and self.server_caps.ensure_per_project_customization():
            params["project"] = project_entity

        return params

    def _translate_update_params(
        self,
        entity_type: str,
        entity_id: int,
        data: Dict,
        multi_entity_update_modes: Optional[Dict],
    ) -> Dict[str, Any]:
        global SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION

        def optimize_field(field_dict):
            if SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION:
                return field_dict
            return {k: _optimize_filter_field(v) for k, v in field_dict.items()}

        full_fields = self._dict_to_list(
            data,
            extra_data=self._dict_to_extra_data(
                multi_entity_update_modes, "multi_entity_update_mode"
            ),
        )
        return {
            "type": entity_type,
            "id": entity_id,
            "fields": [optimize_field(field_dict) for field_dict in full_fields],
        }

    def summarize(
        self,
        entity_type: str,
        filters: Union[List, Dict[str, Any]],
        summary_fields: List[Dict[str, str]],
        filter_operator: Optional[str] = None,
        grouping: Optional[List[GroupingItem]] = None,
        include_archived_projects: bool = True,
    ) -> Dict[str, Any]:
        """
        Summarize field data returned by a query.

        This provides the same functionality as the summaries in the UI. You can specify one or
        more fields to summarize, choose the summary type for each, and optionally group the
        results which will return summary information for each group as well as the total for
        the query.

        **Example: Count all Assets for a Project**

        >>> sg.summarize(entity_type='Asset',
        ...              filters = [['project', 'is', {'type':'Project', 'id':4}]],
        ...              summary_fields=[{'field':'id', 'type':'count'}])
        {'groups': [], 'summaries': {'id': 15}}

        ``summaries`` contains the total summary for the query. Each key is the field summarized
        and the value is the result of the summary operation for the entire result set.

        .. note::
            You cannot perform more than one summary on a field at a time, but you can summarize
            several different fields in the same call.

        **Example: Count all Assets for a Project, grouped by sg_asset_type**

        >>> sg.summarize(entity_type='Asset',
        ...              filters=[['project', 'is', {'type': 'Project', 'id': 4}]],
        ...              summary_fields=[{'field': 'id', 'type': 'count'}],
        ...              grouping=[{'field': 'sg_asset_type', 'type': 'exact', 'direction': 'asc'}])
        {'groups': [{'group_name': 'Character','group_value': 'Character', 'summaries': {'id': 3}},
                    {'group_name': 'Environment','group_value': 'Environment', 'summaries': {'id': 3}},
                    {'group_name': 'Matte Painting', 'group_value': 'Matte Painting', 'summaries': {'id': 1}},
                    {'group_name': 'Prop', 'group_value': 'Prop', 'summaries': {'id': 4}},
                    {'group_name': 'Vehicle', 'group_value': 'Vehicle', 'summaries': {'id': 4}}],
         'summaries': {'id': 15}}

        - ``summaries`` contains the total summary for the query.
        - ``groups`` contains the summary for each group.

            - ``group_name`` is the display name for the group.
            - ``group_value`` is the actual value of the grouping value. This is often the same as
              ``group_name`` but in the case when grouping by entity, the ``group_name`` may be
              ``PuppyA`` and the group_value would be
              ``{'type':'Asset','id':922,'name':'PuppyA'}``.
            - ``summaries`` contains the summary calculation dict for each field requested.

        **Example: Count all Tasks for a Sequence and find the latest due_date**

        >>> sg.summarize(entity_type='Task',
        ...              filters = [
        ...                 ['entity.Shot.sg_sequence', 'is', {'type':'Sequence', 'id':2}],
        ...                 ['sg_status_list', 'is_not', 'na']],
        ...              summary_fields=[{'field':'id', 'type':'count'},
        ...                              {'field':'due_date','type':'latest'}])
        {'groups': [], 'summaries': {'due_date': '2013-07-05', 'id': 30}}

        This shows that the there are 30 Tasks for Shots in the Sequence and the latest ``due_date``
        of any Task is ``2013-07-05``.

        **Example: Count all Tasks for a Sequence, find the latest due_date and group by Shot**

        >>> sg.summarize(entity_type='Task',
        ...              filters = [
        ...                 ['entity.Shot.sg_sequence', 'is', {'type': 'Sequence', 'id': 2}],
        ...                 ['sg_status_list', 'is_not', 'na']],
        ...              summary_fields=[{'field': 'id', 'type': 'count'}, {'field': 'due_date', 'type': 'latest'}],
        ...              grouping=[{'field': 'entity', 'type': 'exact', 'direction': 'asc'}]))
        {'groups': [{'group_name': 'shot_010',
                     'group_value': {'id': 2, 'name': 'shot_010', 'type': 'Shot', 'valid': 'valid'},
                     'summaries': {'due_date': '2013-06-18', 'id': 10}},
                    {'group_name': 'shot_020',
                     'group_value': {'id': 3, 'name': 'shot_020', 'type': 'Shot', 'valid': 'valid'},
                     'summaries': {'due_date': '2013-06-28', 'id': 10}},
                    {'group_name': 'shot_030',
                     'group_value': {'id': 4, 'name': 'shot_030', 'type': 'Shot', 'valid': 'valid'},
                     'summaries': {'due_date': '2013-07-05', 'id': 10}}],
         'summaries': {'due_date': '2013-07-05', 'id': 30}}

        This shows that the there are 30 Tasks for Shots in the Sequence and the latest ``due_date``
        of any Task is ``2013-07-05``. Because the summary is grouped by ``entity``, we can also
        see the summaries for each Shot returned. Each Shot has 10 Tasks and the latest ``due_date``
        for each Shot. The difference between ``group_name`` and ``group_value`` is highlighted in
        this example as the name of the Shot is different from its value.

        **Example: Count all Tasks for a Sequence, find the latest due_date, group by Shot and
        Pipeline Step**

        >>> sg.summarize(entity_type='Task',
        ...                 filters = [
        ...                    ['entity.Shot.sg_sequence', 'is', {'type': 'Sequence', 'id': 2}],
        ...                    ['sg_status_list', 'is_not', 'na']],
        ...                 summary_fields=[{'field': 'id', 'type': 'count'},
        ...                                 {'field': 'due_date', 'type': 'latest'}],
        ...                 grouping=[{'field': 'entity', 'type': 'exact', 'direction': 'asc'},
        ...                           {'field': 'step', 'type': 'exact', 'direction': 'asc'}])
        {'groups': [{'group_name': 'shot_010',
                     'group_value': {'id': 2, 'name': 'shot_010', 'type': 'Shot', 'valid': 'valid'},
                     'groups': [{'group_name': 'Client',
                                 'group_value': {'id': 1, 'name': 'Client', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-05-04', 'id': 1}},
                                {'group_name': 'Online',
                                 'group_value': {'id': 2, 'name': 'Online', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-05-05', 'id': 1}},
                                ...
                                ... truncated for brevity
                                ...
                                {'group_name': 'Comp',
                                 'group_value': {'id': 8, 'name': 'Comp', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-06-18', 'id': 1}}],
                     'summaries': {'due_date': '2013-06-18', 'id': 10}},
                    {'group_name': 'shot_020',
                     'group_value': {'id': 3, 'name': 'shot_020', 'type': 'Shot', 'valid': 'valid'},
                     'groups': [{'group_name': 'Client',
                                 'group_value': {'id': 1, 'name': 'Client', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-05-15', 'id': 1}},
                                {'group_name': 'Online',
                                 'group_value': {'id': 2, 'name': 'Online', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-05-16', 'id': 1}},
                                ...
                                ... truncated for brevity
                                ...
                                {'group_name': 'Comp',
                                 'group_value': {'id': 8, 'name': 'Comp', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-06-28', 'id': 1}}],
                     'summaries': {'due_date': '2013-06-28', 'id': 10}},
                    {'group_name': 'shot_030',
                     'group_value': {'id': 4, 'name': 'shot_030', 'type': 'Shot', 'valid': 'valid'},
                     'groups': [{'group_name': 'Client',
                                 'group_value': {'id': 1, 'name': 'Client', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-05-20', 'id': 1}},
                                {'group_name': 'Online',
                                 'group_value': {'id': 2, 'name': 'Online', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-05-21', 'id': 1}},
                                ...
                                ... truncated for brevity
                                ...
                                {'group_name': 'Comp',
                                 'group_value': {'id': 8, 'name': 'Comp', 'type': 'Step', 'valid': 'valid'},
                                 'summaries': {'due_date': '2013-07-05', 'id': 1}}],
                     'summaries': {'due_date': '2013-07-05', 'id': 10}}],
        'summaries': {'due_date': '2013-07-05', 'id': 30}}

        When grouping my more than one field, the grouping structure is repeated for each sub-group
        and summary values are returned for each group on each level.

        :param str entity_type: The entity type to summarize
        :param list filters: A list of conditions used to filter the find query. Uses the same
            syntax as :meth:`~shotgun_api3.Shotgun.find` method.
        :param list summary_fields: A list of dictionaries with the following keys:

            :field: The internal Shotgun field name you are summarizing.
            :type: The type of summary you are performing on the field. Summary types can be any of
                ``record_count``, ``count``, ``sum``, ``maximum``, ``minimum``, ``average``,
                ``earliest``, ``latest``, ``percentage``, ``status_percentage``, ``status_list``,
                ``checked``, ``unchecked`` depending on the type of field you're summarizing.

        :param str filter_operator: Operator to apply to the filters. Supported values are ``"all"``
            and ``"any"``. These are just another way of defining if the query is an AND or OR
            query. Defaults to ``"all"``.
        :param list grouping: Optional list of dicts with the following keys:

                :field: a string indicating the internal Shotgun field name on ``entity_type`` to
                    group results by.
                :type: A string indicating the type of grouping to perform for each group.
                    Valid types depend on the type of field you are grouping on and can be one of
                    ``exact``, ``tens``, ``hundreds``, ``thousands``, ``tensofthousands``,
                    ``hundredsofthousands``, ``millions``, ``day``, ``week``, ``month``,
                    ``quarter``,``year``, ``clustered_date``, ``oneday``, ``fivedays``,
                    ``entitytype``, ``firstletter``.
                :direction: A string that sets the order to display the grouped results. Valid
                    options are ``asc`` and  ``desc``. Defaults to ``asc``.

        :returns: dictionary containing grouping and summaries keys.
        :rtype: dict
        """

        if not isinstance(grouping, list) and grouping is not None:
            msg = "summarize() 'grouping' parameter must be a list or None"
            raise ValueError(msg)

        if isinstance(filters, (list, tuple)):
            filters = _translate_filters(filters, filter_operator)

        if not include_archived_projects:
            # This defaults to True on the server (no argument is sent)
            # So we only need to check the server version if it is False
            self.server_caps.ensure_include_archived_projects()

        params = {"type": entity_type, "summaries": summary_fields, "filters": filters}

        if include_archived_projects is False:
            # Defaults to True on the server, so only pass it if it's False
            params["include_archived_projects"] = False

        if grouping is not None:
            params["grouping"] = grouping

        records = self._call_rpc("summarize", params)
        return records

    def create(
        self,
        entity_type: str,
        data: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Create a new entity of the specified ``entity_type``.

            >>> data = {
            ...     "project": {"type": "Project", "id": 161},
            ...     "sg_sequence": {"type": "Sequence", "id": 109},
            ...     "code": "001_100",
            ...     'sg_status_list': "ip"
            ... }
            >>> sg.create('Shot', data)
            {'code': '001_100',
             'id': 2557,
             'project': {'id': 161, 'name': 'Pied Piper', 'type': 'Project'},
             'sg_sequence': {'id': 109, 'name': 'Sequence 001', 'type': 'Sequence'},
             'sg_status_list': 'ip',
             'type': 'Shot'}

        :param str entity_type: Shotgun entity type to create.
        :param dict data: Dictionary of fields and corresponding values to set on the new entity. If
            ``image`` or ``filmstrip_image`` fields are provided, the file path will be uploaded
            to the server automatically.
        :param list return_fields: Optional list of additional field values to return from the new
            entity. Defaults to ``id`` field.

            .. seealso:: :ref:`combining-related-queries`

        :returns: Shotgun entity dictionary containing the field/value pairs of all of the fields
            set from the ``data`` parameter as well as the defaults ``type`` and ``id``. If any
            additional fields were provided using the ``return_fields`` parameter, these would be
            included as well.

            .. seealso:: :ref:`entity-fields`

        :rtype: dict
        """

        data = data.copy()
        if not return_fields:
            return_fields = ["id"]

        upload_image = None
        if "image" in data:
            upload_image = data.pop("image")

        upload_filmstrip_image = None
        if "filmstrip_image" in data:
            if not self.server_caps.version or self.server_caps.version < (3, 1, 0):
                raise ShotgunError(
                    "Filmstrip thumbnail support requires server version 3.1 or "
                    "higher, server is %s" % (self.server_caps.version,)
                )
            upload_filmstrip_image = data.pop("filmstrip_image")

        params = {
            "type": entity_type,
            "fields": self._dict_to_list(data),
            "return_fields": return_fields,
        }

        record = self._call_rpc("create", params, first=True)
        result = self._parse_records(record)[0]

        if upload_image:
            self.upload_thumbnail(entity_type, result["id"], upload_image)
            image = self.find_one(
                entity_type, [["id", "is", result.get("id")]], fields=["image"]
            )
            result["image"] = image.get("image")

        if upload_filmstrip_image:
            self.upload_filmstrip_thumbnail(
                entity_type, result["id"], upload_filmstrip_image
            )
            filmstrip = self.find_one(
                entity_type,
                [["id", "is", result.get("id")]],
                fields=["filmstrip_image"],
            )
            result["filmstrip_image"] = filmstrip.get("filmstrip_image")

        return result

    def update(
        self,
        entity_type: str,
        entity_id: int,
        data: Dict[str, Any],
        multi_entity_update_modes: Optional[Dict[str, Any]] = None,
    ) -> BaseEntity:
        """
        Update the specified entity with the supplied data.

        >>> shots = [
        ...    {'type':'Shot', 'id':'40435'},
        ...    {'type':'Shot', 'id':'40438'},
        ...    {'type':'Shot', 'id':'40441'}]
        >>> data = {
        ...    'shots': shots_asset_is_in,
        ...    'sg_status_list':'rev'}
        >>> sg.update("Asset", 55, data)
        {'type': 'Shot',
         'id': 55,
         'sg_status_`list`': 'rev',
         'shots': [{'id': 40435, 'name': '100_010', 'type': 'Shot', 'valid': 'valid'},
                   {'id': 40438, 'name': '100_040', 'type': 'Shot', 'valid': 'valid'},
                   {'id': 40441, 'name': '100_070', 'type': 'Shot', 'valid': 'valid'}]
        }

        :param str entity_type: Entity type to update.
        :param id entity_id: id of the entity to update.
        :param dict data: key/value pairs where key is the field name and value is the value to set
            for that field. This method does not restrict the updating of fields hidden in the web
            UI via the Project Tracking Settings panel.
        :param dict multi_entity_update_modes: Optional dict indicating what update mode to use
            when updating a multi-entity link field. The keys in the dict are the fields to set
            the mode for, and the values from the dict are one of ``set``, ``add``, or ``remove``.
            Defaults to ``set``.
            ::

                multi_entity_update_modes={"shots": "add", "assets": "remove"}

        :returns: Dictionary of the fields updated, with the default keys `type` and `id` added as well.
        :rtype: dict
        """

        data = data.copy()
        upload_image = None
        if "image" in data and data["image"] is not None:
            upload_image = data.pop("image")
        upload_filmstrip_image = None
        if "filmstrip_image" in data:
            if not self.server_caps.version or self.server_caps.version < (3, 1, 0):
                raise ShotgunError(
                    "Filmstrip thumbnail support requires server version 3.1 or "
                    "higher, server is %s" % (self.server_caps.version,)
                )
            upload_filmstrip_image = data.pop("filmstrip_image")

        if data:
            params = self._translate_update_params(
                entity_type, entity_id, data, multi_entity_update_modes
            )
            record = self._call_rpc("update", params)
            result = self._parse_records(record)[0]
        else:
            result = {"id": entity_id, "type": entity_type}

        if upload_image:
            self.upload_thumbnail(entity_type, entity_id, upload_image)
            image = self.find_one(
                entity_type, [["id", "is", result.get("id")]], fields=["image"]
            )
            result["image"] = image.get("image")

        if upload_filmstrip_image:
            self.upload_filmstrip_thumbnail(
                entity_type, result["id"], upload_filmstrip_image
            )
            filmstrip = self.find_one(
                entity_type,
                [["id", "is", result.get("id")]],
                fields=["filmstrip_image"],
            )
            result["filmstrip_image"] = filmstrip.get("filmstrip_image")

        return result

    def delete(self, entity_type: str, entity_id: int) -> bool:
        """
        Retire the specified entity.

        Entities in Shotgun are not "deleted" destructively, they are instead, "retired". This
        means they are placed in the trash where they are no longer accessible to users.

        The entity can be brought back to life using :meth:`~shotgun_api3.Shotgun.revive`.

            >>> sg.delete("Shot", 2557)
            True

        :param str entity_type: Shotgun entity type to delete.
        :param id entity_id: ``id`` of the entity to delete.
        :returns: ``True`` if the entity was deleted, ``False`` otherwise (for example, if the
            entity was already deleted).
        :rtype: bool
        :raises: :class:`Fault` if entity does not exist (deleted or not).
        """

        params = {"type": entity_type, "id": entity_id}

        return self._call_rpc("delete", params)

    def revive(self, entity_type: str, entity_id: int) -> bool:
        """
        Revive an entity that has previously been deleted.

        >>> sg.revive("Shot", 860)
        True

        :param str entity_type: Shotgun entity type to revive.
        :param int entity_id: id of the entity to revive.
        :returns: ``True`` if the entity was revived, ``False`` otherwise (e.g. if the
            entity is not currently retired).
        :rtype: bool
        """

        params = {"type": entity_type, "id": entity_id}

        return self._call_rpc("revive", params)

    def batch(self, requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Make a batch request of several :meth:`~shotgun_api3.Shotgun.create`,
        :meth:`~shotgun_api3.Shotgun.update`, and :meth:`~shotgun_api3.Shotgun.delete` calls.

        All requests are performed within a transaction, so either all will complete or none will.

        Ex. Make a bunch of shots::

            batch_data = []
            for i in range(1,100):
                data = {
                    "code": "shot_%04d" % i,
                    "project": project
                }
                batch_data.append({"request_type": "create", "entity_type": "Shot", "data": data})
            sg.batch(batch_data)

        Example output::

             [{'code': 'shot_0001',
               'type': 'Shot',
               'id': 3624,
               'project': {'id': 4, 'name': 'Demo Project', 'type': 'Project'}},
              ...
              ... and a bunch more ...
              ...
              {'code': 'shot_0099',
               'type': 'Shot',
               'id': 3722,
               'project': {'id': 4, 'name': 'Demo Project', 'type': 'Project'}}]

        Ex. All three types of requests in one batch::

            batch_data = [
              {"request_type": "create", "entity_type": "Shot", "data": {"code": "New Shot 1", "project": project}},
              {"request_type": "update", "entity_type": "Shot", "entity_id": 3624, "data": {"code": "Changed 1"}},
              {"request_type": "delete", "entity_type": "Shot", "entity_id": 3624}
            ]
            sg.batch(batch_data)

        Example output::

             [{'code': 'New Shot 1', 'type': 'Shot', 'id': 3723,
               'project': {'id': 4, 'name': 'Demo Project', 'type': 'Project'}},
              {'code': 'Changed 1', 'type': 'Shot', 'id': 3624},
              True]

        :param list requests: A list of dict's of the form which have a request_type key and also
            specifies:

            - create: ``entity_type``, data dict of fields to set
            - update: ``entity_type``, ``entity_id``, data dict of fields to set,
                      and optionally ``multi_entity_update_modes``
            - delete: ``entity_type`` and entity_id
        :returns: A list of values for each operation. Create and update requests return a dict of
            the fields updated. Delete requests return ``True`` if the entity was deleted.
        :rtype: list
        """

        if not isinstance(requests, list):
            raise ShotgunError(
                "batch() expects a list.  Instead was sent a %s" % type(requests)
            )

        # If we have no requests, just return an empty list immediately.
        # Nothing to process means nothing to get results of.
        if len(requests) == 0:
            return []

        calls = []

        def _required_keys(message, required_keys, data):
            missing = set(required_keys) - set(data.keys())
            if missing:
                raise ShotgunError(
                    "%s missing required key: %s. "
                    "Value was: %s." % (message, ", ".join(missing), data)
                )

        for req in requests:
            _required_keys("Batched request", ["request_type", "entity_type"], req)
            request_params = {
                "request_type": req["request_type"],
                "type": req["entity_type"],
            }

            if req["request_type"] == "create":
                _required_keys("Batched create request", ["data"], req)
                request_params["fields"] = self._dict_to_list(req["data"])
                request_params["return_fields"] = req.get("return_fields") or ["id"]
            elif req["request_type"] == "update":
                _required_keys("Batched update request", ["entity_id", "data"], req)
                request_params["id"] = req["entity_id"]
                request_params["fields"] = self._dict_to_list(
                    req["data"],
                    extra_data=self._dict_to_extra_data(
                        req.get("multi_entity_update_modes"), "multi_entity_update_mode"
                    ),
                )
                if "multi_entity_update_mode" in req:
                    request_params["multi_entity_update_mode"] = req[
                        "multi_entity_update_mode"
                    ]
            elif req["request_type"] == "delete":
                _required_keys("Batched delete request", ["entity_id"], req)
                request_params["id"] = req["entity_id"]
            else:
                raise ShotgunError(
                    "Invalid request_type '%s' for batch" % (req["request_type"])
                )
            calls.append(request_params)
        records = self._call_rpc("batch", calls)
        return self._parse_records(records)

    def work_schedule_read(
        self,
        start_date: str,
        end_date: str,
        project: Optional[Dict[str, Any]] = None,
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Return the work day rules for a given date range.

        .. versionadded:: 3.0.9
            Requires Shotgun server v3.2.0+

        This returns the defined WorkDayRules between the ``start_date`` and ``end_date`` inclusive
        as a dict where the key is the date and the value is another dict describing the rule for
        that date.

        Rules are represented by a dict with the following keys:

        :description: the description entered into the work day rule exception if applicable.
        :reason: one of six options:

            - STUDIO_WORK_WEEK: standard studio schedule applies
            - STUDIO_EXCEPTION: studio-wide exception applies
            - PROJECT_WORK_WEEK: standard project schedule applies
            - PROJECT_EXCEPTION: project-specific exception applies
            - USER_WORK_WEEK: standard user work week applies
            - USER_EXCEPTION: user-specific exception applies

        :working: boolean indicating whether it is a "working" day or not.

        >>> sg.work_schedule_read("2015-12-21", "2015-12-25")
        {'2015-12-21': {'description': None,
                        'reason': 'STUDIO_WORK_WEEK',
                        'working': True},
         '2015-12-22': {'description': None,
                        'reason': 'STUDIO_WORK_WEEK',
                        'working': True},
         '2015-12-23': {'description': None,
                        'reason': 'STUDIO_WORK_WEEK',
                        'working': True},
         '2015-12-24': {'description': 'Closed for Christmas Eve',
                        'reason': 'STUDIO_EXCEPTION',
                        'working': False},
         '2015-12-25': {'description': 'Closed for Christmas',
                        'reason': 'STUDIO_EXCEPTION',
                        'working': False}}


        :param str start_date: Start date of date range. ``YYYY-MM-DD``
        :param str end_date: End date of date range. ``YYYY-MM-DD``
        :param dict project: Optional Project entity to query `WorkDayRules` for.
        :param dict user: Optional HumanUser entity to query WorkDayRules for.
        :returns: Complex dict containing each date and the WorkDayRule defined for that date
            between the ``start_date`` and ``end date`` inclusive. See above for details.
        :rtype: dict
        """

        if not self.server_caps.version or self.server_caps.version < (3, 2, 0):
            raise ShotgunError(
                "Work schedule support requires server version 3.2 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        if not isinstance(start_date, str) or not isinstance(end_date, str):
            raise ShotgunError(
                "The start_date and end_date arguments must be strings in YYYY-MM-DD format"
            )

        params = dict(
            start_date=start_date, end_date=end_date, project=project, user=user
        )

        return self._call_rpc("work_schedule_read", params)

    def work_schedule_update(
        self,
        date: str,
        working: bool,
        description: Optional[str] = None,
        project: Optional[Dict[str, Any]] = None,
        user: Optional[Dict[str, Any]] = None,
        recalculate_field: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Update the work schedule for a given date.

        .. versionadded:: 3.0.9
            Requires Shotgun server v3.2.0+

        If neither ``project`` nor ``user`` are passed in, the studio work schedule will be updated.
        ``project`` and ``user`` can only be used exclusively of each other.

        >>> sg.work_schedule_update ("2015-12-31", working=False,
        ...                          description="Studio closed for New Years Eve", project=None,
        ...                          user=None, recalculate_field=None)
        {'date': '2015-12-31',
         'description': "Studio closed for New Years Eve",
         'project': None,
         'user': None,
         'working': False}

        :param str date: Date of WorkDayRule to update. ``YYY-MM-DD``
        :param bool working: Indicates whether the day is a working day or not.
        :param str description: Optional reason for time off.
        :param dict project: Optional Project entity to assign the rule to. Cannot be used with the
            ``user`` param.
        :param dict user: Optional HumanUser entity to assign the rule to. Cannot be used with the
            ``project`` param.
        :param str recalculate_field: Optional schedule field that will be recalculated on Tasks
            when they are affected by a change in working schedule. Options are ``due_date`` or
            ``duration``. Defaults to the value set in the Shotgun web application's Site
            Preferences.
        :returns: dict containing key/value pairs for each value of the work day rule updated.
        :rtype: dict
        """

        if not self.server_caps.version or self.server_caps.version < (3, 2, 0):
            raise ShotgunError(
                "Work schedule support requires server version 3.2 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        if not isinstance(date, str):
            raise ShotgunError("The date argument must be string in YYYY-MM-DD format")

        params = dict(
            date=date,
            working=working,
            description=description,
            project=project,
            user=user,
            recalculate_field=recalculate_field,
        )

        return self._call_rpc("work_schedule_update", params)

    def export_page(self, page_id, format, layout_name=None):
        """
        Export the specified page to the given format.

        This method allows you to export a page to CSV.

        Respective layout or page should be marked as API Exportable in the Flow Production Tracking UI.

        If ``layout_name`` is not passed in, the default layout name will be used.

        For more information, see `documentation <https://help.autodesk.com/view/SGSUB/ENU/?guid=SG_Tutorials_tu_export_csv_html#enable-api-export-for-a-page>`_ .

            >>> sg.export_page(12345, "csv", layout_name="My Layout")
            "ID,Name,Status\\n1,Shot 001,ip\\n2,    Shot 002,rev\\n"
            >>> sg.export_page(12345, "csv")
            "ID,Name,Status\\n1,Shot 001,ip\\n2,Shot 002,rev\\n"

        :param int page_id: The ID of the page to export.
        :param str format: The format to export the page to. Supported format is ``"csv"``.
        :param str layout_name: Optional layout name. This should be the name of the layout seen in the Flow Production Tracking UI.
        :returns: string containing data of the given page.
        :rtype: string
        """

        params = dict(format=format, page_id=page_id, layout_name=layout_name)

        return self._call_rpc("export_page", params)

    def follow(self, user: Dict[str, Any], entity: Dict[str, Any]) -> Dict[str, Any]:
        """
        Add the entity to the user's followed entities.

        If the user is already following the entity, the method will succeed but nothing will be
        changed on the server-side.

            >>> sg.follow({"type": "HumanUser", "id": 42}, {"type": "Shot", "id": 2050})
            {'followed': True, 'user': {'type': 'HumanUser', 'id': 42},
             'entity': {'type': 'Shot', 'id': 2050}}

        :param dict user: User entity that will follow the entity.
        :param dict entity: Shotgun entity to be followed.
        :returns: dict with ``"followed": True`` as well as key/values for the params that were
            passed in.
        :rtype: dict
        """

        if not self.server_caps.version or self.server_caps.version < (5, 1, 22):
            raise ShotgunError(
                "Follow support requires server version 5.2 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        params = dict(user=user, entity=entity)

        return self._call_rpc("follow", params)

    def unfollow(self, user: Dict[str, Any], entity: Dict[str, Any]) -> Dict[str, Any]:
        """
        Remove entity from the user's followed entities.

        This does nothing if the user is not following the entity.

        >>> sg.unfollow({"type": "HumanUser", "id": 42}, {"type": "Shot", "id": 2050})
        {'entity': {'type': 'Shot', 'id': 2050}, 'user': {'type': 'HumanUser', 'id': 42},
         'unfollowed': True}

        :param dict user: User entity that will unfollow the entity.
        :param dict entity: Entity to be unfollowed
        :returns: dict with ``"unfollowed": True`` as well as key/values for the params that were
            passed in.
        :rtype: dict
        """

        if not self.server_caps.version or self.server_caps.version < (5, 1, 22):
            raise ShotgunError(
                "Follow support requires server version 5.2 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        params = dict(user=user, entity=entity)

        return self._call_rpc("unfollow", params)

    def followers(self, entity: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Return all followers for an entity.

            >>> sg.followers({"type": "Shot", "id": 2050})
            [{'status': 'act', 'valid': 'valid', 'type': 'HumanUser', 'name': 'Richard Hendriks',
              'id': 42},
             {'status': 'act', 'valid': 'valid', 'type': 'HumanUser', 'name': 'Bertram Gilfoyle',
              'id': 33},
             {'status': 'act', 'valid': 'valid', 'type': 'HumanUser', 'name': 'Dinesh Chugtai',
              'id': 57}]

        :param dict entity: Entity to find followers of.
        :returns: list of dicts representing each user following the entity
        :rtype: list
        :versionadded:
        """

        if not self.server_caps.version or self.server_caps.version < (5, 1, 22):
            raise ShotgunError(
                "Follow support requires server version 5.2 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        params = dict(entity=entity)

        return self._call_rpc("followers", params)

    def following(
        self,
        user: Dict[str, Any],
        project: Optional[Dict[str, Any]] = None,
        entity_type: Optional[str] = None,
    ) -> List[BaseEntity]:
        """
        Return all entity instances a user is following.

        Optionally, a project and/or entity_type can be supplied to restrict returned results.

            >>> user = {"type": "HumanUser", "id": 1234}
            >>> project = {"type": "Project", "id": 1234}
            >>> entity_type = "Task"
            >>> sg.following(user, project=project, entity_type=entity_type)
            [{"type":"Task", "id":1},
             {"type":"Task", "id":2},
             {"type":"Task", "id":3}]

        :param dict user: Find what this person is following.
        :param dict project: Optional filter to only return results from a specific project.
        :param str entity_type: Optional filter to only return results from one entity type.
        :returns: list of dictionaries, each containing entity type & id's being followed.
        :rtype: list
        """

        self.server_caps.ensure_user_following_support()

        params = {"user": user}
        if project:
            params["project"] = project
        if entity_type:
            params["entity_type"] = entity_type

        return self._call_rpc("following", params)

    def schema_entity_read(
        self, project_entity: Optional[BaseEntity] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Return all active entity types, their display names, and their visibility.

        If the project parameter is specified, the schema visibility for the given project is
        being returned. If the project parameter is omitted or set to ``None``, a full listing is
        returned where per-project entity type visibility settings are not considered.

        >>> sg.schema_entity_read()
        {'ActionMenuItem': {'name': {'editable': False, 'value': 'Action Menu Item'},
                            'visible': {'editable': False, 'value': True}},
         'ApiUser': {'name': {'editable': False, 'value': 'Script'},
                     'visible': {'editable': False, 'value': True}},
         'AppWelcomeUserConnection': {'name': {'editable': False,
                                               'value': 'App Welcome User Connection'},
                                      'visible': {'editable': False, 'value': True}},
         'Asset': {'name': {'editable': False, 'value': 'Asset'},
                   'visible': {'editable': False, 'value': True}},
         'AssetAssetConnection': {'name': {'editable': False,
                                           'value': 'Asset Asset Connection'},
                                  'visible': {'editable': False, 'value': True}},
         '...'
        }

        :param dict project_entity: Optional Project entity specifying which project to return
            the listing for. If omitted or set to ``None``, per-project visibility settings are
            not taken into consideration and the global list is returned. Example:
            ``{'type': 'Project', 'id': 3}``
        :returns: dict of Entity Type to dict containing the display name.
        :rtype: dict

        .. note::
            The returned display names for this method will be localized when the ``localize`` Shotgun config property is set to ``True``. See :ref:`localization` for more information.
        """

        params: Dict[str, Any] = {}

        params = self._add_project_param(params, project_entity)

        if params:
            return self._call_rpc("schema_entity_read", params)
        else:
            return self._call_rpc("schema_entity_read", None)

    def schema_read(
        self, project_entity: Optional[BaseEntity] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Get the schema for all fields on all entities.

        .. note::
            If ``project_entity`` is not specified, everything is reported as visible.

        >>> sg.schema_read()
        {'ActionMenuItem': {'created_at': {'data_type': {'editable': False, 'value': 'date_time'},
                                           'description': {'editable': True,  'value': ''},
                                           'editable': {'editable': False, 'value': False},
                                           'entity_type': {'editable': False, 'value': 'ActionMenuItem'},
                                           'mandatory': {'editable': False, 'value': False},
                                           'name': {'editable': True, 'value': 'Date Created'},
                                           'properties': {'default_value': {'editable': False, 'value': None},
                                                          'summary_default': {'editable': True, 'value': 'none'}},
                                           'unique': {'editable': False, 'value': False},
                                           'visible': {'editable': False, 'value': True}},
                            'created_by': {'data_type': {'editable': False,'value': 'entity'},
                                           'description': {'editable': True,'value': ''},
                                           'editable': {'editable': False,'value': False},
                                           'entity_type': {'editable': False,'value': 'ActionMenuItem'},
                                           'mandatory': {'editable': False,'value': False},
                                           'name': {'editable': True,'value': 'Created by'},
                                           'properties': {'default_value': {'editable': False,'value': None},
                                                          'summary_default': {'editable': True,'value': 'none'},
                                                          'valid_types': {'editable': True,'value':
                                                                          ['HumanUser','ApiUser']}},
                                           'unique': {'editable': False,'value': False},
                                           'visible': {'editable': False,'value': True}},
                            ...
                            ...
         ...
         ...
         'Version': {'client_approved': {'data_type': {'editable': False,'value': 'checkbox'},
                                         'description': {'editable': True,'value': ''},
                                         'editable': {'editable': False,'value': True},
                                         'entity_type': {'editable': False,'value': 'Version'},
                                         'mandatory': {'editable': False,'value': False},
                                         'name': {'editable': True,'value': 'Client Approved'},
                                         'properties': {'default_value': {'editable': False,'value': False},
                                                        'summary_default': {'editable': False,'value': 'none'}},
                                         'unique': {'editable': False,'value': False},
                                         'visible': {'editable': False,'value': True}},
                     ...
                     ...
         ...
         ...
        }

        :param dict project_entity: Optional, Project entity specifying which project to return
            the listing for. If omitted or set to ``None``, per-project visibility settings are
            not taken into consideration and the global list is returned. Example:
            ``{'type': 'Project', 'id': 3}``. Defaults to ``None``.
        :returns: A nested dict object containing a key/value pair for all fields of all entity
            types. Properties that are ``'editable': True``, can be updated using the
            :meth:`~shotgun_api3.Shotgun.schema_field_update` method.
        :rtype: dict

        .. note::
            The returned display names for this method will be localized when the ``localize`` Shotgun config property is set to ``True``. See :ref:`localization` for more information.
        """

        params: Dict[str, Any] = {}

        params = self._add_project_param(params, project_entity)

        if params:
            return self._call_rpc("schema_read", params)
        else:
            return self._call_rpc("schema_read", None)

    def schema_field_read(
        self,
        entity_type: str,
        field_name: Optional[str] = None,
        project_entity: Optional[BaseEntity] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Get schema for all fields on the specified entity type or just the field name specified
        if provided.

        .. note::
            Unlike how the results of a :meth:`~shotgun_api3.Shotgun.find` can be pumped into a
            :meth:`~shotgun_api3.Shotgun.create` or :meth:`~shotgun_api3.Shotgun.update`, the
            results of :meth:`~shotgun_api3.Shotgun.schema_field_read` are not compatible with
            the format used for :meth:`~shotgun_api3.Shotgun.schema_field_create` or
            :meth:`~shotgun_api3.Shotgun.schema_field_update`. If you need to pipe the results
            from :meth:`~shotgun_api3.Shotgun.schema_field_read` into a
            :meth:`~shotgun_api3.Shotgun.schema_field_create` or
            :meth:`~shotgun_api3.Shotgun.schema_field_update`, you will need to reformat the
            data in your script.

        .. note::
            If you don't specify a ``project_entity``, everything is reported as visible.

        .. note::
            The returned display names for this method will be localized when the ``localize`` Shotgun config property is set to ``True``. See :ref:`localization` for more information.

        >>> sg.schema_field_read('Asset', 'shots')
        {'shots': {'data_type': {'editable': False, 'value': 'multi_entity'},
                   'description': {'editable': True, 'value': ''},
                   'editable': {'editable': False, 'value': True},
                   'entity_type': {'editable': False, 'value': 'Asset'},
                   'mandatory': {'editable': False, 'value': False},
                   'name': {'editable': True, 'value': 'Shots'},
                   'properties': {'default_value': {'editable': False,
                                                    'value': None},
                                  'summary_default': {'editable': True,
                                                      'value': 'none'},
                                  'valid_types': {'editable': True,
                                                  'value': ['Shot']}},
                   'unique': {'editable': False, 'value': False},
                   'visible': {'editable': False, 'value': True}}}

        :param str entity_type: Entity type to get the schema for.
        :param str field_name: Optional internal Shotgun name of the field to get the schema
            definition for. If this parameter is excluded or set to ``None``, data structures of
            all fields will be returned. Defaults to ``None``. Example: ``sg_temp_field``.
        :param dict project_entity: Optional Project entity specifying which project to return
            the listing for. If omitted or set to ``None``, per-project visibility settings are
            not taken into consideration and the global list is returned. Example:
            ``{'type': 'Project', 'id': 3}``
        :returns: a nested dict object containing a key/value pair for the ``field_name`` specified
            and its properties, or if no field_name is specified, for all the fields of the
            ``entity_type``. Properties that are ``'editable': True``, can be updated using the
            :meth:`~shotgun_api3.Shotgun.schema_field_update` method.
        :rtype: dict
        """

        params = {
            "type": entity_type,
        }

        if field_name:
            params["field_name"] = field_name

        params = self._add_project_param(params, project_entity)

        return self._call_rpc("schema_field_read", params)

    def schema_field_create(
        self,
        entity_type: str,
        data_type: str,
        display_name: str,
        properties: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Create a field for the specified entity type.

        .. note::
            If the internal Shotgun field name computed from the provided ``display_name`` already
            exists, the internal Shotgun field name will automatically be appended with ``_1`` in
            order to create a unique name. The integer suffix will be incremented by 1 until a
            unique name is found.

        >>> properties = {"summary_default": "count", "description": "Complexity breakdown of Asset"}
        >>> sg.schema_field_create("Asset", "text", "Complexity", properties)
        'sg_complexity'

        :param str entity_type: Entity type to add the field to.
        :param str data_type: Shotgun data type for the new field.
        :param str display_name: Specifies the display name of the field you are creating. The
            system name will be created from this display name and returned upon successful
            creation.
        :param dict properties: Dict of valid properties for the new field. Use this to specify
            other field properties such as the 'description' or 'summary_default'.
        :returns: The internal Shotgun name for the new field, this is different to the
            ``display_name`` parameter passed in.
        :rtype: str
        """

        params = {
            "type": entity_type,
            "data_type": data_type,
            "properties": [{"property_name": "name", "value": display_name}],
        }
        params["properties"].extend(
            self._dict_to_list(properties, key_name="property_name", value_name="value")
        )

        return self._call_rpc("schema_field_create", params)

    def schema_field_update(
        self,
        entity_type: str,
        field_name: str,
        properties: Dict[str, Any],
        project_entity: Optional[BaseEntity] = None,
    ) -> bool:
        """
        Update the properties for the specified field on an entity.

        .. note::
            Although the property name may be the key in a nested dictionary, like
            'summary_default', it is treated no differently than keys that are up
            one level, like 'description'.

        >>> properties = {"name": "Test Number Field Renamed", "summary_default": "sum",
        ...               "description": "this is only a test"}
        >>> sg.schema_field_update("Asset", "sg_test_number", properties)
        True

        :param str entity_type: Entity type of field to update.
        :param str field_name: Internal Shotgun name of the field to update.
        :param dict properties: Dictionary with key/value pairs where the key is the property to be
            updated and the value is the new value.
        :param dict project_entity: Optional Project entity specifying which project to modify the
            ``visible`` property for. If ``visible`` is present in ``properties`` and
            ``project_entity`` is not set, an exception will be raised. Example:
            ``{'type': 'Project', 'id': 3}``
        :returns: ``True`` if the field was updated.

        .. note::
            The ``project_entity`` parameter can only affect the state of the ``visible`` property
            and has no impact on other properties.

        :rtype: bool
        """

        params = {
            "type": entity_type,
            "field_name": field_name,
            "properties": [
                {"property_name": k, "value": v} for k, v in (properties or {}).items()
            ],
        }
        params = self._add_project_param(params, project_entity)
        return self._call_rpc("schema_field_update", params)

    def schema_field_delete(self, entity_type: str, field_name: str) -> bool:
        """
        Delete the specified field from the entity type.

        >>> sg.schema_field_delete("Asset", "sg_temp_field")
        True

        :param str entity_type: Entity type to delete the field from.
        :param str field_name: Internal Shotgun name of the field to delete.
        :returns: ``True`` if the field was deleted.
        :rtype: bool
        """

        params = {"type": entity_type, "field_name": field_name}

        return self._call_rpc("schema_field_delete", params)

    def schema_field_delete_permanent(
        self, entity_type: str, field_name: str
    ) -> Dict[str, str]:
        """
        Permanently delete a retired field from the entity type (destructive).

        The field must already be retired (``schema_field_delete``).

        >>> sg.schema_field_delete("Asset", "sg_temp_field")
        True
        >>> sg.schema_field_delete_permanent("Asset", "sg_temp_field")
        {'entity_type': 'Asset', 'field_name': 'sg_temp_field'}

        :param str entity_type: Entity type the field belongs to.
        :param str field_name: Internal Shotgun name of the retired field.
        :returns: Dict with ``entity_type`` and ``field_name`` when deletion succeeds.
        :rtype: dict
        """

        params = {"type": entity_type, "field_name": field_name}

        return self._call_rpc("schema_field_delete_permanent", params)

    def add_user_agent(self, agent: str) -> None:
        """
        Add agent to the user-agent header.

        Appends agent to the user-agent string sent with every API request.

        >>> sg.add_user_agent("my_tool 1.0")

        :param str agent: string to append to user-agent.
        """
        self._user_agents.append(agent)

    def reset_user_agent(self) -> None:
        """
        Reset user agent to the default value.

        Example default user-agent::

            shotgun-json (3.0.17); Python 2.6 (Mac); ssl OpenSSL 1.0.2d 9 Jul 2015 (validate)

        """
        ua_platform = "Unknown"
        if self.client_caps.platform is not None:
            ua_platform = self.client_caps.platform.capitalize()

        # create ssl validation string based on settings
        self._user_agents = [
            "shotgun-json (%s)" % __version__,
            "Python %s (%s)" % (self.client_caps.py_version, ua_platform),
            "ssl %s" % (self.client_caps.ssl_version),
        ]

    def set_session_uuid(self, session_uuid: str) -> None:
        """
        Set the browser session_uuid in the current Shotgun API instance.

        When this is set, any events generated by the API will include the ``session_uuid`` value
        on the corresponding EventLogEntries. If there is a current browser session open with
        this ``session_uuid``, the browser will display updates for these events.

        >>> sg.set_session_uuid("5a1d49b0-0c69-11e0-a24c-003048d17544")

        :param str session_uuid: The uuid of the browser session to be updated.
        """

        self.config.session_uuid = session_uuid
        return

    def share_thumbnail(
        self,
        entities: List[Dict[str, Any]],
        thumbnail_path: Optional[str] = None,
        source_entity: Optional[BaseEntity] = None,
        filmstrip_thumbnail: bool = False,
        **kwargs: Any,
    ) -> int:
        """
        Associate a thumbnail with more than one Shotgun entity.

        .. versionadded:: 3.0.9
            Requires Shotgun server v4.0.0+

        Share the thumbnail from between entities without requiring uploading the thumbnail file
        multiple times. You can use this in two ways:

        1) Upload an image to set as the thumbnail on multiple entities.
        2) Update multiple entities to point to an existing entity's thumbnail.

        .. note::
            When sharing a filmstrip thumbnail, it is required to have a static thumbnail in
            place before the filmstrip will be displayed in the Shotgun web UI.
            If the :ref:`thumbnail is still processing and is using a placeholder
            <interpreting_image_field_strings>`, this method will error.

        Simple use case:

        >>> thumb = '/data/show/ne2/100_110/anim/01.mlk-02b.jpg'
        >>> e = [{'type': 'Version', 'id': 123}, {'type': 'Version', 'id': 456}]
        >>> sg.share_thumbnail(entities=e, thumbnail_path=thumb)
        4271

        >>> e = [{'type': 'Version', 'id': 123}, {'type': 'Version', 'id': 456}]
        >>> sg.share_thumbnail(entities=e, source_entity={'type':'Version', 'id': 789})
        4271

        :param list entities: The entities to update to point to the shared  thumbnail provided in
            standard entity dict format::

                [{'type': 'Version', 'id': 123},
                 {'type': 'Version', 'id': 456}]
        :param str thumbnail_path: The full path to the local thumbnail file to upload and share.
            Required if ``source_entity`` is not provided.
        :param dict source_entity: The entity whos thumbnail will be the source for sharing.
            Required if ``source_entity`` is not provided.
        :param bool filmstrip_thumbnail: ``True`` to share the filmstrip thumbnail. ``False`` to
            share the static thumbnail. Defaults to ``False``.
        :returns: ``id`` of the Attachment entity representing the source thumbnail that is shared.
        :rtype: int
        :raises: :class:`ShotgunError` if not supported by server version or improperly called,
            or :class:`ShotgunThumbnailNotReady` if thumbnail is still pending.
        """
        if not self.server_caps.version or self.server_caps.version < (4, 0, 0):
            raise ShotgunError(
                "Thumbnail sharing support requires server "
                "version 4.0 or higher, server is %s" % (self.server_caps.version,)
            )

        if not isinstance(entities, list) or len(entities) == 0:
            raise ShotgunError(
                "'entities' parameter must be a list of entity "
                "hashes and may not be empty"
            )

        for e in entities:
            if not isinstance(e, dict) or "id" not in e or "type" not in e:
                raise ShotgunError(
                    "'entities' parameter must be a list of "
                    "entity hashes with at least 'type' and 'id' keys.\nInvalid "
                    "entity: %s" % e
                )

        if (not thumbnail_path and not source_entity) or (
            thumbnail_path and source_entity
        ):
            raise ShotgunError(
                "You must supply either thumbnail_path OR source_entity."
            )

        # upload thumbnail
        if thumbnail_path:
            source_entity = entities.pop(0)
            if filmstrip_thumbnail:
                thumb_id = self.upload_filmstrip_thumbnail(
                    source_entity["type"], source_entity["id"], thumbnail_path, **kwargs
                )
            else:
                thumb_id = self.upload_thumbnail(
                    source_entity["type"], source_entity["id"], thumbnail_path, **kwargs
                )
        else:
            if (
                not isinstance(source_entity, dict)
                or "id" not in source_entity
                or "type" not in source_entity
            ):
                raise ShotgunError(
                    "'source_entity' parameter must be a dict "
                    "with at least 'type' and 'id' keys.\nGot: %s (%s)"
                    % (source_entity, type(source_entity))
                )

        # only 1 entity in list and we already uploaded the thumbnail to it
        if len(entities) == 0:
            return thumb_id

        # update entities with source_entity thumbnail
        entities_str = []
        for e in entities:
            entities_str.append("%s_%s" % (e["type"], e["id"]))
        # format for post request
        if filmstrip_thumbnail:
            filmstrip_thumbnail = 1
        params = {
            "entities": ",".join(entities_str),
            "source_entity": "%s_%s" % (source_entity["type"], source_entity["id"]),
            "filmstrip_thumbnail": filmstrip_thumbnail,
        }

        url = urllib.parse.urlunparse(
            (
                self.config.scheme,
                self.config.server,
                "/upload/share_thumbnail",
                None,
                None,
                None,
            )
        )

        result = self._send_form(url, params)

        if result.startswith("1:"):
            # clearing thumbnail returns no attachment_id
            try:
                attachment_id = int(result.split(":", 2)[1].split("\n", 1)[0])
            except ValueError:
                attachment_id = None
        elif result.startswith("2"):
            raise ShotgunThumbnailNotReady("Unable to share thumbnail: %s" % result)
        else:
            raise ShotgunError("Unable to share thumbnail: %s" % result)

        return attachment_id

    def upload_thumbnail(
        self, entity_type: str, entity_id: int, path: str, **kwargs: Any
    ) -> int:
        """
        Upload a file from a local path and assign it as the thumbnail for the specified entity.

        .. note::
            Images will automatically be re-sized on the server to generate a size-appropriate image
            file. However, the original file is retained as well and is accessible when you click
            on the thumbnail image in the web UI. If you are using a local install of Shotgun and
            have not enabled S3, this can eat up disk space if you're uploading really large source
            images for your thumbnails.

        You can un-set (aka clear) a thumbnail on an entity using the
        :meth:`~shotgun_api3.Shotgun.update` method and setting the **image** field to ``None``.
        This will also unset the ``filmstrip_thumbnail`` field if it is set.

        Supported image file types include ``.jpg` and ``.png`` (preferred) but will also accept.
        ``.gif```, ``.tif``, ``.tiff``, ``.bmp``, ``.exr``, ``.dpx``, and ``.tga``.

        This method wraps over :meth:`~shotgun_api3.Shotgun.upload`. Additional keyword arguments
        passed to this method will be forwarded to the :meth:`~shotgun_api3.Shotgun.upload` method.

        :param str entity_type: Entity type to set the thumbnail for.
        :param int entity_id: Id of the entity to set the thumbnail for.
        :param str path: Full path to the thumbnail file on disk.
        :returns: Id of the new attachment
        :rtype: int
        """
        return self.upload(
            entity_type, entity_id, path, field_name="thumb_image", **kwargs
        )

    def upload_filmstrip_thumbnail(
        self, entity_type: str, entity_id: int, path: str, **kwargs: Any
    ) -> int:
        """
        Upload filmstrip thumbnail to specified entity.

        .. versionadded:: 3.0.9
            Requires Shotgun server v3.1.0+

        Uploads a file from a local directory and assigns it as the filmstrip thumbnail for the
        specified entity. The image must be a horizontal strip of any number of frames that are
        exactly 240 pixels wide. Therefore the whole strip must be an exact multiple of 240 pixels
        in width. The height can be anything (and will depend on the aspect ratio of the frames).
        Any image file type that works for thumbnails will work for filmstrip thumbnails.

        Filmstrip thumbnails will only be visible in the Thumbnail field on an entity if a
        regular thumbnail image is also uploaded to the entity. The standard thumbnail is
        displayed by default as the poster frame. Then, on hover, the filmstrip thumbnail is
        displayed and updated based on your horizontal cursor position for scrubbing. On mouseout,
        the default thumbnail is displayed again as the poster frame.

        The url for a filmstrip thumbnail on an entity is available by querying for the
        ``filmstrip_image field``.

        You can un-set (aka clear) a thumbnail on an entity using the
        :meth:`~shotgun_api3.Shotgun.update` method and setting the **image** field to ``None``.
        This will also unset the ``filmstrip_thumbnail`` field if it is set.

        This method wraps over :meth:`~shotgun_api3.Shotgun.upload`. Additional keyword arguments
        passed to this method will be forwarded to the :meth:`~shotgun_api3.Shotgun.upload` method.

        >>> filmstrip_thumbnail = '/data/show/ne2/100_110/anim/01.mlk-02b_filmstrip.jpg'
        >>> sg.upload_filmstrip_thumbnail("Version", 27, filmstrip_thumbnail)
        87

        :param str entity_type: Entity type to set the filmstrip thumbnail for.
        :param int entity_id: Id of the entity to set the filmstrip thumbnail for.
        :param str path: Full path to the filmstrip thumbnail file on disk.
        :returns: Id of the new Attachment entity created for the filmstrip thumbnail
        :rtype: int
        """
        if not self.server_caps.version or self.server_caps.version < (3, 1, 0):
            raise ShotgunError(
                "Filmstrip thumbnail support requires server version 3.1 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        return self.upload(
            entity_type, entity_id, path, field_name="filmstrip_thumb_image", **kwargs
        )

    def upload(
        self,
        entity_type: str,
        entity_id: int,
        path: str,
        field_name: Optional[str] = None,
        display_name: Optional[str] = None,
        tag_list: Optional[str] = None,
        created_at: Optional[datetime.datetime] = None,
    ) -> int:
        """
        Upload a file to the specified entity.

        Creates an Attachment entity for the file in Shotgun and links it to the specified entity.
        You can optionally store the file in a field on the entity, change the display name, and
        assign tags to the Attachment.

        .. note::
          Make sure to have retries for file uploads. Failures when uploading will occasionally happen.
          When it does, immediately retrying to upload usually works

        >>> mov_file = '/data/show/ne2/100_110/anim/01.mlk-02b.mov'
        >>> sg.upload("Shot", 423, mov_file, field_name="sg_latest_quicktime",
        ...           display_name="Latest QT")
        72

        :param str entity_type: Entity type to link the upload to.
        :param int entity_id: Id of the entity to link the upload to.
        :param str path: Full path to an existing non-empty file on disk to upload.
        :param str field_name: The internal Shotgun field name on the entity to store the file in.
            This field must be a File/Link field type.
        :param str display_name: The display name to use for the file. Defaults to the file name.
        :param str tag_list: comma-separated string of tags to assign to the file.
        :param datetime.datetime created_at: Optional datetime value to set as the created_at
            time for the Attachment entity. If ``None``, the server will use the current time.
        :returns: Id of the Attachment entity that was created for the image.
        :rtype: int
        :raises: :class:`ShotgunError` on upload failure.
        """
        # Basic validations of the file to upload.
        path = os.path.abspath(os.path.expanduser(path or ""))

        # We need to check for string encodings that we aren't going to be able
        # to support later in the upload process. If the given path wasn't already
        # unicode, we will try to decode it as utf-8, and if that fails then we
        # have to raise a sane exception. This will always work for ascii and utf-8
        # encoded strings, but will fail on some others if the string includes non
        # ascii characters.
        if not isinstance(path, str):
            try:
                path = path.decode("utf-8")
            except UnicodeDecodeError:
                raise ShotgunError(
                    "Could not upload the given file path. It is encoded as "
                    "something other than utf-8 or ascii. To upload this file, "
                    "it can be string encoded as utf-8, or given as unicode: %s" % path
                )

        if not os.path.isfile(path):
            raise ShotgunError("Path must be a valid file, got '%s'" % path)
        if os.path.getsize(path) == 0:
            raise ShotgunError("Path cannot be an empty file: '%s'" % path)

        if created_at is not None:
            if not isinstance(created_at, datetime.datetime):
                raise ShotgunError(
                    "created_at must be a datetime.datetime instance, got '%s'"
                    % type(created_at)
                )

        is_thumbnail = field_name in [
            "thumb_image",
            "filmstrip_thumb_image",
            "image",
            "filmstrip_image",
        ]

        # Supported types can be directly uploaded to Cloud storage
        if self._requires_direct_s3_upload(entity_type, field_name):
            return self._upload_to_storage(
                entity_type,
                entity_id,
                path,
                field_name,
                display_name,
                tag_list,
                is_thumbnail,
                created_at,
            )
        else:
            return self._upload_to_sg(
                entity_type,
                entity_id,
                path,
                field_name,
                display_name,
                tag_list,
                is_thumbnail,
                created_at,
            )

    def _upload_to_storage(
        self,
        entity_type: str,
        entity_id: int,
        path: str,
        field_name: Optional[str],
        display_name: Optional[str],
        tag_list: Optional[str],
        is_thumbnail: bool,
        created_at: Optional[datetime.datetime] = None,
    ) -> int:
        """
        Internal function to upload a file to the Cloud storage and link it to the specified entity.

        :param str entity_type: Entity type to link the upload to.
        :param int entity_id: Id of the entity to link the upload to.
        :param str path: Full path to an existing non-empty file on disk to upload.
        :param str field_name: The internal Shotgun field name on the entity to store the file in.
            This field must be a File/Link field type.
        :param str display_name: The display name to use for the file. Defaults to the file name.
        :param str tag_list: comma-separated string of tags to assign to the file.
        :param bool is_thumbnail: indicates if the attachment is a thumbnail.
        :param datetime created_at: The datetime to set for the attachment.
        :returns: Id of the Attachment entity that was created for the image.
        :rtype: int
        """

        filename = os.path.basename(path)

        # Step 1: get the upload url

        is_multipart_upload = os.path.getsize(path) > self._MULTIPART_UPLOAD_CHUNK_SIZE

        upload_info = self._get_attachment_upload_info(
            is_thumbnail, filename, is_multipart_upload, created_at=created_at
        )

        # Step 2: upload the file
        # We upload large files in multiple parts because it is more robust
        # (and required when using S3 storage)
        if is_multipart_upload:
            self._multipart_upload_file_to_storage(path, upload_info)
        else:
            self._upload_file_to_storage(path, upload_info["upload_url"])

        # Step 3: create the attachment

        url = urllib.parse.urlunparse(
            (
                self.config.scheme,
                self.config.server,
                "/upload/api_link_file",
                None,
                None,
                None,
            )
        )

        params = {
            "entity_type": entity_type,
            "entity_id": entity_id,
            "upload_link_info": upload_info["upload_info"],
        }

        params.update(self._auth_params())

        if is_thumbnail:
            if field_name == "filmstrip_thumb_image" or field_name == "filmstrip_image":
                params["filmstrip"] = True
        else:
            if display_name is None:
                display_name = filename
            # we allow linking to nothing for generic reference use cases
            if field_name is not None:
                params["field_name"] = field_name
            params["display_name"] = display_name
            # None gets converted to a string and added as a tag...
            if tag_list:
                params["tag_list"] = tag_list
            if created_at is not None:
                params["created_at"] = created_at

        result = self._send_form(url, params)
        if not result.startswith("1"):
            raise ShotgunError(
                "Could not upload file successfully, but "
                "not sure why.\nPath: %s\nUrl: %s\nError: %s" % (path, url, result)
            )

        LOG.debug("Attachment linked to content on Cloud storage")

        attachment_id = int(result.split(":", 2)[1].split("\n", 1)[0])
        return attachment_id

    def _upload_to_sg(
        self,
        entity_type: str,
        entity_id: int,
        path: str,
        field_name: Optional[str],
        display_name: Optional[str],
        tag_list: Optional[str],
        is_thumbnail: bool,
        created_at: Optional[datetime.datetime] = None,
    ) -> int:
        """
        Internal function to upload a file to Shotgun and link it to the specified entity.

        :param str entity_type: Entity type to link the upload to.
        :param int entity_id: Id of the entity to link the upload to.
        :param str path: Full path to an existing non-empty file on disk to upload.
        :param str field_name: The internal Shotgun field name on the entity to store the file in.
            This field must be a File/Link field type.
        :param str display_name: The display name to use for the file. Defaults to the file name.
        :param str tag_list: comma-separated string of tags to assign to the file.
        :param bool is_thumbnail: indicates if the attachment is a thumbnail.
        :param datetime created_at: The datetime to set for the attachment.
        :returns: Id of the Attachment entity that was created for the image.
        :rtype: int
        """

        params = {
            "entity_type": entity_type,
            "entity_id": entity_id,
        }

        params.update(self._auth_params())

        if is_thumbnail:
            url = urllib.parse.urlunparse(
                (
                    self.config.scheme,
                    self.config.server,
                    "/upload/publish_thumbnail",
                    None,
                    None,
                    None,
                )
            )
            params["thumb_image"] = open(path, "rb")
            if field_name == "filmstrip_thumb_image" or field_name == "filmstrip_image":
                params["filmstrip"] = True
        else:
            url = urllib.parse.urlunparse(
                (
                    self.config.scheme,
                    self.config.server,
                    "/upload/upload_file",
                    None,
                    None,
                    None,
                )
            )
            if display_name is None:
                display_name = os.path.basename(path)
            # we allow linking to nothing for generic reference use cases
            if field_name is not None:
                params["field_name"] = field_name
            params["display_name"] = display_name
            # None gets converted to a string and added as a tag...
            if tag_list:
                params["tag_list"] = tag_list
            if created_at is not None:
                params["created_at"] = created_at.isoformat()

            params["file"] = open(path, "rb")

        result = self._send_form(url, params)

        if not result.startswith("1"):
            raise ShotgunError(
                "Could not upload file successfully, but "
                "not sure why.\nPath: %s\nUrl: %s\nError: %s" % (path, url, result)
            )

        attachment_id = int(result.split(":", 2)[1].split("\n", 1)[0])
        return attachment_id

    def _get_attachment_upload_info(
        self,
        is_thumbnail: bool,
        filename: str,
        is_multipart_upload: bool,
        created_at: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """
        Internal function to get the information needed to upload a file to Cloud storage.

        :param bool is_thumbnail: indicates if the attachment is a thumbnail.
        :param str filename: name of the file that will be uploaded.
        :param bool is_multipart_upload: Indicates if we want multi-part upload information back.
        :param datetime created_at: Optional datetime to use as the upload timestamp.
            When provided, the server generates the S3 key with this timestamp so that
            the Attachment's created_at and its storage path stay in sync.

        :returns: dictionary containing upload details from the server.
            These details are used throughout the upload process.
        :rtype: dict
        """

        if is_thumbnail:
            upload_type = "Thumbnail"
        else:
            upload_type = "Attachment"

        params = {"upload_type": upload_type, "filename": filename}

        params["multipart_upload"] = is_multipart_upload

        if created_at is not None:
            params["created_at"] = created_at.isoformat()

        upload_url = "/upload/api_get_upload_link_info"
        url = urllib.parse.urlunparse(
            (self.config.scheme, self.config.server, upload_url, None, None, None)
        )

        upload_info = self._send_form(url, params)
        if not upload_info.startswith("1"):
            raise ShotgunError(
                "Could not get upload_url but "
                "not sure why.\nPath: %s\nUrl: %s\nError: %s"
                % (filename, url, upload_info)
            )

        LOG.debug("Completed rpc call to %s" % (upload_url))

        upload_info_parts = upload_info.split("\n")

        return {
            "upload_url": upload_info_parts[1],
            "timestamp": upload_info_parts[2],
            "upload_type": upload_info_parts[3],
            "upload_id": upload_info_parts[4],
            "upload_info": upload_info,
        }

    def download_attachment(
        self,
        attachment: Union[Dict[str, Any], bool] = False,
        file_path: Optional[str] = None,
        attachment_id: Optional[int] = None,
    ) -> Union[str, bytes, None]:
        """
        Download the file associated with a Shotgun Attachment.

            >>> version = sg.find_one("Version", [["id", "is", 7115]], ["sg_uploaded_movie"])
            >>> local_file_path = "/var/tmp/%s" % version["sg_uploaded_movie"]["name"]
            >>> sg.download_attachment(version["sg_uploaded_movie"], file_path=local_file_path)
            /var/tmp/100b_scene_output_v032.mov

        .. warning::

            On older (< v5.1.0) Shotgun versions, non-downloadable files
            on Shotgun don't raise exceptions, they cause a server error which
            returns a 200 with the page content.

        :param dict attachment: Usually a dictionary representing an Attachment entity.
            The dictionary should have a ``url`` key that specifies the download url.
            Optionally, the dictionary can be a standard entity hash format with ``id`` and
            ``type`` keys as long as ``"type"=="Attachment"``. This is only supported for
            backwards compatibility (#22150).

            If an int value is passed in, the Attachment entity with the matching id will
            be downloaded from the Shotgun server.
        :param str file_path: Optional file path to write the data directly to local disk. This
            avoids loading all of the data in memory and saves the file locally at the given path.
        :param id attachment_id: (deprecated) Optional ``id`` of the Attachment entity in Shotgun to
            download.

            .. note:
                This parameter exists only for backwards compatibility for scripts specifying
                the parameter with keywords.
        :returns: If ``file_path`` is provided, returns the path to the file on disk.  If
            ``file_path`` is ``None``, returns the actual data of the file, as bytes.
        :rtype: str | bytes
        """
        # backwards compatibility when passed via keyword argument
        if attachment is False:
            if type(attachment_id) == int:
                attachment = attachment_id
            else:
                raise TypeError(
                    "Missing parameter 'attachment'. Expected a "
                    "dict, int, NoneType value or"
                    "an int for parameter attachment_id"
                )
        # write to disk
        if file_path:
            try:
                fp = open(file_path, "wb")
            except IOError as e:
                raise IOError(
                    "Unable to write Attachment to disk using " "file_path. %s" % e
                )

        url = self.get_attachment_download_url(attachment)
        if url is None:
            return None

        cookie_handler = None
        if self.config.server in url:
            # We only need to set the auth cookie for downloads from Shotgun server
            cookie_handler = self.get_auth_cookie_handler()

        opener = self._build_opener(cookie_handler)
        try:
            request = urllib.request.Request(url)
            request.add_header("user-agent", "; ".join(self._user_agents))
            req = opener.open(request)
            if file_path:
                shutil.copyfileobj(req, fp)
            else:
                attachment = req.read()
        # 400 [sg] Attachment id doesn't exist or is a local file
        # 403 [s3] link is invalid
        except urllib.error.URLError as e:
            if file_path:
                fp.close()
            err = "Failed to open %s\n%s" % (url, e)
            if hasattr(e, "code"):
                if e.code == 400:
                    err += "\nAttachment may not exist or is a local file?"
                elif e.code == 403:
                    # Only parse the body if it is an Amazon S3 url.
                    if (
                        url.find("s3.amazonaws.com") != -1
                        and e.headers["content-type"] == "application/xml"
                    ):
                        body = [
                            line.decode("utf-8") if isinstance(line, bytes) else line
                            for line in e.readlines()
                        ]

                        if body:
                            try:
                                root = xml.etree.ElementTree.fromstring("".join(body))
                                message_elem = root.find(".//Message")
                                if message_elem is not None and message_elem.text:
                                    err = f"{err} - {message_elem.text}"
                            except xml.etree.ElementTree.ParseError:
                                err = f"{err}\n{''.join(body)}\n"
                elif e.code == 409 or e.code == 410:
                    # we may be dealing with a file that is pending/failed a malware scan, e.g:
                    # 409: This file is undergoing a malware scan, please try again in a few minutes
                    # 410: File scanning has detected malware and the file has been quarantined
                    lines = e.readlines()
                    if lines:
                        err += "\n%s\n" % "".join(lines)
            raise ShotgunFileDownloadError(err)
        else:
            if file_path:
                if not fp.closed:
                    fp.close()
                return file_path
            else:
                return attachment

    def get_auth_cookie_handler(self) -> urllib.request.HTTPCookieProcessor:
        """
        Return an urllib cookie handler containing a cookie for FPTR
        authentication.

        Looks up session token and sets that in a cookie in the :mod:`urllib2`
        handler.
        This is used internally for downloading attachments from FPTR.
        """
        sid = self.get_session_token()
        cj = http.cookiejar.LWPCookieJar()
        c = http.cookiejar.Cookie(
            "0",
            "_session_id",
            sid,
            None,
            False,
            self.config.server,
            False,
            False,
            "/",
            True,
            False,
            None,
            True,
            None,
            None,
            {},
        )
        cj.set_cookie(c)
        return urllib.request.HTTPCookieProcessor(cj)

    def get_attachment_download_url(
        self, attachment: Optional[Union[int, dict[str, Any]]]
    ) -> str:
        """
        Return the URL for downloading provided Attachment.

        :param mixed attachment: Usually a dict representing An Attachment entity in Shotgun to
            return the download url for. If the ``url`` key is present, it will be used as-is for
            the download url. If the ``url`` key is not present, a url will be constructed pointing
            at the current Shotgun server for downloading the Attachment entity using the ``id``.

            If ``None`` is passed in, it is silently ignored in order to avoid raising an error when
            results from a :meth:`~shotgun_api3.Shotgun.find` are passed off to
            :meth:`~shotgun_api3.Shotgun.download_attachment`

        .. note::
            Support for passing in an int representing the Attachment ``id`` is deprecated

        :returns: the download URL for the Attachment or ``None`` if ``None`` was passed to
            ``attachment`` parameter.
        :rtype: str
        """
        # TODO: Support for a standard entity hash should be removed: #22150
        attachment_id = None
        if isinstance(attachment, int):
            attachment_id = attachment
        elif isinstance(attachment, dict):
            try:
                url = attachment["url"]
            except KeyError:
                if (
                    "id" in attachment
                    and "type" in attachment
                    and attachment["type"] == "Attachment"
                ):
                    attachment_id = attachment["id"]
                else:
                    raise ValueError("Missing 'url' key in Attachment dict")
        elif attachment is None:
            url = None
        else:
            raise TypeError(
                "Unable to determine download url. Expected "
                "dict, int, or NoneType. Instead got %s" % type(attachment)
            )

        if attachment_id:
            url = urllib.parse.urlunparse(
                (
                    self.config.scheme,
                    self.config.server,
                    "/file_serve/attachment/%s"
                    % urllib.parse.quote(str(attachment_id)),
                    None,
                    None,
                    None,
                )
            )
        return url

    def authenticate_human_user(
        self, user_login: str, user_password: str, auth_token: Optional[str] = None
    ) -> Union[Dict[str, Any], None]:
        """
        Authenticate Shotgun HumanUser.

        Authenticates a user given the login, password, and optionally, one-time auth token (when
        two-factor authentication is required). The user must be a ``HumanUser`` entity and the
        account must be active.

        >>> sg.authenticate_human_user("rhendriks", "c0mPre$Hi0n", None)
        {"type": "HumanUser", "id": 123, "name": "Richard Hendriks"}

        :param str user_login: Login name of Shotgun HumanUser
        :param str user_password: Password for Shotgun HumanUser
        :param str auth_token: One-time token required to authenticate Shotgun HumanUser
            when two-factor authentication is turned on.
        :returns: Standard Shotgun dictionary representing the HumanUser if authentication
            succeeded. ``None`` if authentication failed for any reason.
        :rtype: dict
        """
        if not user_login:
            raise ValueError("Please supply a username to authenticate.")

        if not user_password:
            raise ValueError("Please supply a password for the user.")

        # Override permissions on Config obj
        original_login = self.config.user_login
        original_password = self.config.user_password
        original_auth_token = self.config.auth_token

        self.config.user_login = user_login
        self.config.user_password = user_password
        self.config.auth_token = auth_token

        try:
            return self.find_one(
                "HumanUser",
                [["sg_status_list", "is", "act"], ["login", "is", user_login]],
                ["id", "login"],
                "",
                "all",
            )
        finally:
            self.config.user_login = original_login
            self.config.user_password = original_password
            self.config.auth_token = original_auth_token

    def update_project_last_accessed(
        self, project: Dict[str, Any], user: Optional[Dict[str, Any]] = None
    ) -> None:
        """
        Update a Project's ``last_accessed_by_current_user`` field to the current timestamp.

        This helps keep track of the recent Projects each user has worked on and enables scripts
        and apps to use this information to display "Recent Projects" for users as a convenience.

        .. versionadded::
            Requires Shotgun v5.3.20+

        >>> sg.update_project_last_accessed({"type": "Project", "id": 66},
        ...                                 {"type": "HumanUser", "id": 43})

        :param dict project: Standard Project entity dictionary
        :param dict user: Standard user entity dictionary. This is optional if the current API
            instance is using user-based authenitcation, or has specified ``sudo_as_login``. In
            these cases, if ``user`` is not provided, the ``sudo_as_login`` value or ``login``
            value from the current instance will be used instead.
        """
        if self.server_caps.version and self.server_caps.version < (5, 3, 20):
            raise ShotgunError(
                "update_project_last_accessed requires server version 5.3.20 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        if not user:
            # Try to use sudo as user if present
            if self.config.sudo_as_login:
                user = self.find_one(
                    "HumanUser", [["login", "is", self.config.sudo_as_login]]
                )
            # Try to use login if present
            if self.config.user_login:
                user = self.find_one(
                    "HumanUser", [["login", "is", self.config.user_login]]
                )

        params = {
            "project_id": project["id"],
        }
        if user:
            params["user_id"] = user["id"]

        record = self._call_rpc("update_project_last_accessed_by_current_user", params)
        self._parse_records(record)[0]

    def note_thread_read(
        self, note_id: int, entity_fields: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """
        Return the full conversation for a given note, including Replies and Attachments.

        Returns a complex data structure on the following form::

            [{'content': 'Please add more awesomeness to the color grading.',
              'created_at': '2015-07-14 21:33:28 UTC',
              'created_by': {'id': 38,
                             'name': 'John Pink',
                             'status': 'act',
                             'type': 'HumanUser',
                             'valid': 'valid'},
              'id': 6013,
              'type': 'Note'},
             {'created_at': '2015-07-14 21:33:32 UTC',
              'created_by': {'id': 38,
                             'name': 'John Pink',
                             'status': 'act',
                             'type': 'HumanUser',
                             'valid': 'valid'},
              'id': 159,
              'type': 'Attachment'},
             {'content': 'More awesomeness added',
              'created_at': '2015-07-14 21:54:51 UTC',
              'id': 5,
              'type': 'Reply',
              'user': {'id': 38,
                       'name': 'David Blue',
                       'status': 'act',
                       'type': 'HumanUser',
                       'valid': 'valid'}}]

        The list is returned in descending chronological order.

        If you wish to include additional fields beyond the ones that are
        returned by default, you can specify these in an entity_fields
        dictionary. This dictionary should be keyed by entity type and each
        key should contain a list of fields to retrieve, for example::

            { "Note":       ["created_by.HumanUser.image",
                             "addressings_to",
                             "playlist",
                             "user" ],
              "Reply":      ["content"],
              "Attachment": ["filmstrip_image",
                            "local_storage",
                            "this_file",
                            "image"]
            }

        :param int note_id: The id for the note to be retrieved
        :param dict entity_fields: Additional fields to retrieve as part of the request.
            See above for details.
        :returns: A list of dictionaries. See above for example.
        :rtype: list
        """

        if self.server_caps.version and self.server_caps.version < (6, 2, 0):
            raise ShotgunError(
                "note_thread requires server version 6.2.0 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        entity_fields = entity_fields or {}

        if not isinstance(entity_fields, dict):
            raise ValueError("entity_fields parameter must be a dictionary")

        params = {"note_id": note_id, "entity_fields": entity_fields}

        record = self._call_rpc("note_thread_contents", params)
        result = self._parse_records(record)
        return result

    def text_search(
        self,
        text: str,
        entity_types: Dict[str, Any],
        project_ids: Optional[List] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Search across the specified entity types for the given text.

        This method can be used to implement auto completion or a Shotgun global search. The method
        requires a text input phrase that is at least three characters long, or an exception will
        be raised.

        Several ways to limit the results of the query are available:

        - Using the ``project_ids`` parameter, you can provide a list of Project ids to search
          across. Leaving this at its default value of ``None`` will search across all Shotgun data.

        - You need to define which subset of entity types to search using the ``entity_types``
          parameter. Each of these entity types can be associated with a filter query to further
          reduce the list of matches. The filter list is using the standard filter syntax used by
          for example the :meth:`~shotgun_api3.Shotgun.find` method.

        **Example: Constrain the search to all Tasks but Character Assets only**

        >>> entity_types = {
        ...     "Asset": [["sg_asset_type", "is", "Character"]],
        ...     "Task": []
        ... }
        >>> sg.text_search("bunny", entity_types)
        {'matches': [{'id': 734,
                      'type': 'Asset',
                      'name': 'Bunny',
                      'project_id': 65,
                      'image': 'https://...',
                      'links': ['', ''],
                      'status': 'fin'},
                      ...
                      {'id': 558,
                       'type': 'Task'
                       'name': 'FX',
                       'project_id': 65,
                       'image': 'https://...',
                       'links': ['Shot', 'bunny_010_0010'],
                       'status': 'fin'}],
            'terms': ['bunny']}

        The links field will contain information about any linked entity. This is useful when, for
        example, presenting Tasks and you want to display what Shot or Asset the Task is associated
        with.

        :param str text: Text to search for. This must be at least three characters long, or an
            exception will be raised.
        :param dict entity_types: Dictionary to specify which entity types to search across. See
            above for usage examples.
        :param list project_ids: List of Projects to search. By default, all projects will be
            searched.
        :param int limit: Specify the maximum number of matches to return.
        :returns: A complex dictionary structure, see above for example.
        :rtype: dict
        """
        if self.server_caps.version and self.server_caps.version < (6, 2, 0):
            raise ShotgunError(
                "auto_complete requires server version 6.2.0 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        # convert entity_types structure into the form
        # that the API endpoint expects
        if not isinstance(entity_types, dict):
            raise ValueError("entity_types parameter must be a dictionary")

        api_entity_types = {}
        for entity_type, filter_list in entity_types.items():

            if isinstance(filter_list, (list, tuple)):
                resolved_filters = _translate_filters(filter_list, filter_operator=None)
                api_entity_types[entity_type] = resolved_filters
            else:
                raise ValueError(
                    "value of entity_types['%s'] must "
                    "be a list or tuple." % entity_type
                )

        project_ids = project_ids or []

        params = {
            "text": text,
            "entity_types": api_entity_types,
            "project_ids": project_ids,
            "max_results": limit,
        }

        record = self._call_rpc("query_display_name_cache", params)
        result = self._parse_records(record)[0]
        return result

    def activity_stream_read(
        self,
        entity_type: str,
        entity_id: int,
        entity_fields: Optional[Dict[str, Any]] = None,
        min_id: Optional[int] = None,
        max_id: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Retrieve activity stream data from Shotgun.

        This data corresponds to the data that is displayed in the
        Activity tab for an entity in the Shotgun Web UI.

        A complex data structure on the following form will be
        returned from Shotgun::

            {'earliest_update_id': 50,
             'entity_id': 65,
             'entity_type': 'Project',
             'latest_update_id': 79,
             'updates': [{'created_at': '2015-07-15 11:06:55 UTC',
                          'created_by': {'id': 38,
                                         'image': '6641',
                                         'name': 'John Smith',
                                         'status': 'act',
                                         'type': 'HumanUser'},
                          'id': 79,
                          'meta': {'entity_id': 6004,
                                   'entity_type': 'Version',
                                   'type': 'new_entity'},
                          'primary_entity': {'id': 6004,
                                             'name': 'Review_turntable_v2',
                                             'status': 'rev',
                                             'type': 'Version'},
                          'read': False,
                          'update_type': 'create'},
                         {...},
                        ]
            }

        The main payload of the return data can be found inside the 'updates'
        key, containing a list of dictionaries. This list is always returned
        in descending date order. Each item may contain different fields
        depending on their update type. The primary_entity key represents the
        main Shotgun entity that is associated with the update. By default,
        this entity is returned with a set of standard fields. By using the
        entity_fields parameter, you can extend the returned data to include
        additional fields. If for example you wanted to return the asset type
        for all assets and the linked sequence for all Shots, pass the
        following entity_fields::

            {"Shot": ["sg_sequence"], "Asset": ["sg_asset_type"]}

        Deep queries can be used in this syntax if you want to
        traverse into connected data.

        :param str entity_type: Entity type to retrieve activity stream for
        :param int entity_id: Entity id to retrieve activity stream for
        :param list entity_fields: List of additional fields to include.
                              See above for details
        :param int max_id: Do not retrieve ids greater than this id.
                       This is useful when implementing paging.
        :param int min_id: Do not retrieve ids lesser than this id.
                       This is useful when implementing caching of
                       the event stream data and you want to
                       "top up" an existing cache.
        :param int limit: Limit the number of returned records. If not specified,
                      the system default will be used.
        :returns: A complex activity stream data structure. See above for details.
        :rtype: dict
        """
        if self.server_caps.version and self.server_caps.version < (6, 2, 0):
            raise ShotgunError(
                "activity_stream requires server version 6.2.0 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        # set up parameters to send to server.
        entity_fields = entity_fields or {}

        if not isinstance(entity_fields, dict):
            raise ValueError("entity_fields parameter must be a dictionary")

        params = {
            "type": entity_type,
            "id": entity_id,
            "max_id": max_id,
            "min_id": min_id,
            "limit": limit,
            "entity_fields": entity_fields,
        }

        record = self._call_rpc("activity_stream", params)
        result = self._parse_records(record)[0]
        return result

    def nav_expand(self, path: str, seed_entity_field=None, entity_fields=None):
        """
        Expand the navigation hierarchy for the supplied path.

        .. warning::

            This is an experimental method that is not officially part of the
            python-api. Usage of this method is discouraged. This method's name,
            arguments, and argument types may change at any point.

        """
        return self._call_rpc(
            "nav_expand",
            {
                "path": path,
                "seed_entity_field": seed_entity_field,
                "entity_fields": entity_fields,
            },
        )

    def nav_search_string(
        self, root_path: str, search_string: str, seed_entity_field=None
    ):
        """
        Search function adapted to work with the navigation hierarchy.

        .. warning::

            This is an experimental method that is not officially part of the
            python-api. Usage of this method is discouraged. This method's name,
            arguments, and argument types may change at any point.
        """
        return self._call_rpc(
            "nav_search",
            {
                "root_path": root_path,
                "seed_entity_field": seed_entity_field,
                "search_criteria": {"search_string": search_string},
            },
        )

    def nav_search_entity(
        self,
        root_path: str,
        entity: Dict[str, Any],
        seed_entity_field: Optional[Dict[str, Any]] = None,
    ):
        """
        Search function adapted to work with the navigation hierarchy.

        .. warning::

            This is an experimental method that is not officially part of the
            python-api. Usage of this method is discouraged. This method's name,
            arguments, and argument types may change at any point.

        """
        return self._call_rpc(
            "nav_search",
            {
                "root_path": root_path,
                "seed_entity_field": seed_entity_field,
                "search_criteria": {"entity": entity},
            },
        )

    def get_session_token(self) -> str:
        """
        Get the session token associated with the current session.

        If a session token has already been established, this is returned, otherwise a new one is
        generated on the server and returned.

        >>> sg.get_session_token()
        dd638be7d07c39fa73d935a775558a50

        :returns: String containing a session token.
        :rtype: str
        """
        if self.config.session_token:
            return self.config.session_token

        rv = self._call_rpc("get_session_token", None)
        session_token = (rv or {}).get("session_id")
        if not session_token:
            raise RuntimeError("Could not extract session_id from %s", rv)
        self.config.session_token = session_token

        return session_token

    def preferences_read(self, prefs: Optional[List] = None) -> Dict[str, Any]:
        """
        Get a subset of the site preferences.

        >>> sg.preferences_read()
        {
            "pref_name": "pref value"
        }

        :param list prefs: An optional list of preference names to return.
        :returns: Dictionary of preferences and their values.
        :rtype: dict
        """
        if self.server_caps.version and self.server_caps.version < (7, 10, 0):
            raise ShotgunError(
                "preferences_read requires server version 7.10.0 or "
                "higher, server is %s" % (self.server_caps.version,)
            )

        prefs = prefs or []

        return self._call_rpc("preferences_read", {"prefs": prefs})

    def user_subscriptions_read(self) -> List:
        """
        Get the list of user subscriptions.

        :returns: A list of user subscriptions where each subscription is a
            dictionary containing the ``humanUserId`` and ``subscription``
            fields.
        :rtype: list
        """

        return self._call_rpc("user_subscriptions_read", None)

    def user_subscriptions_create(
        self, users: List[Dict[str, Union[str, List[str], None]]]
    ) -> bool:
        """
        Assign subscriptions to users.

        :param list users: list of user subscriptions to assign.
            Each subscription must be a dictionary with the ``humanUserId`` and
            ``subscription`` fields.
            The ``subscription`` is either ``None``, a single string, or an
            array of strings with subscription information.

        :returns: ``True`` if the request succedeed, ``False`` if otherwise.
        :rtype: bool
        """

        response = self._call_rpc("user_subscriptions_create", {"users": users})

        if not isinstance(response, dict):
            return False

        return response.get("status") == "success"

    def schema_permission_group_read(
        self,
        permission_group_code: Optional[str] = None,
        permission_rule_set_entity_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        List permission groups the caller may inspect (read-only).

        Callers without the ``set_permissions`` permission see only their own group;
        administrators see all groups for the requested ``permission_rule_set_entity_type``.

        :param str permission_group_code: (optional) Filter to a single group code.
        :param str permission_rule_set_entity_type: (optional) ``HumanUser`` (people roles)
            or ``ApiUser`` (script roles). Defaults to the caller's entity type.
        :returns: List of permission group summary dicts (``id``, ``code``,
            ``display_name``, ``entity_type``, ``parent_set_id``, ``updated_at``).
        :rtype: list
        """
        params: Dict[str, Any] = {}
        if permission_group_code is not None:
            params["permission_group_code"] = permission_group_code
        if permission_rule_set_entity_type is not None:
            params["permission_rule_set_entity_type"] = permission_rule_set_entity_type

        if params:
            return self._call_rpc("schema_permission_group_read", params)
        return self._call_rpc("schema_permission_group_read", None)

    def schema_permission_entity_read(
        self,
        permission_group_code: str,
        entity_type: str,
        permission_rule_set_entity_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Read entity-level permissions for one permission group and entity type.

        Returns the same configuration as the Permissions UI, including normalized
        ``actions`` (read, create, update, retire, delete) alongside the raw
        ``permissions`` hash.

        :param str permission_group_code: Permission group code.
        :param str entity_type: Entity type name (e.g. ``Project``, ``Shot``).
        :param str permission_rule_set_entity_type: (optional) ``HumanUser`` or ``ApiUser``
            scope for resolving the group.
        :returns: Dict with ``permission_group``, ``entity_type``, ``permissions``,
            and ``actions``.
        :rtype: dict
        """
        params: Dict[str, Any] = {
            "permission_group_code": permission_group_code,
            "type": entity_type,
        }
        if permission_rule_set_entity_type is not None:
            params["permission_rule_set_entity_type"] = permission_rule_set_entity_type

        return self._call_rpc("schema_permission_entity_read", params)

    def schema_permission_field_read(
        self,
        permission_group_code: str,
        entity_type: str,
        permission_rule_set_entity_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Read field-level permissions for one permission group and entity type.

        Each field entry includes ``see`` and ``update`` access. Fields the caller
        cannot see are omitted unless the caller has ``set_permissions``.

        :param str permission_group_code: Permission group code.
        :param str entity_type: Entity type name (e.g. ``Project``, ``Shot``).
        :param str permission_rule_set_entity_type: (optional) ``HumanUser`` or ``ApiUser``
            scope for resolving the group.
        :returns: Dict with ``permission_group``, ``entity_type``, and ``fields``.
        :rtype: dict
        """
        params: Dict[str, Any] = {
            "permission_group_code": permission_group_code,
            "type": entity_type,
        }
        if permission_rule_set_entity_type is not None:
            params["permission_rule_set_entity_type"] = permission_rule_set_entity_type

        return self._call_rpc("schema_permission_field_read", params)

    def custom_entity_read(self, entity_type: str) -> Dict[str, Any]:
        """
        Read the current configuration of a Custom Entity.

        >>> sg.custom_entity_read("CustomEntity08")
        {
            "entity_type": "CustomEntity08",
            "enabled": True,
            "display_name": "My Shots",
            "entity_config": {"enable_tasks": True, ...}
        }

        :param str entity_type: The Custom Entity type to read, in its singular
            CamelCase form (e.g. ``"CustomEntity08"``). Required.
        :returns: The entity config snapshot dict with ``entity_type``, ``enabled``,
            ``display_name``, and ``entity_config``. It also includes ``description``
            when the entity is enabled and the server has the Custom Entity
            description feature turned on.
        :rtype: dict
        :raises shotgun_api3.ShotgunError: if the entity type is invalid (fault code 104).
        """
        self.server_caps.ensure_custom_entity_config_support()

        return self._call_rpc("custom_entity_read", {"entity_type": entity_type})

    def custom_entity_enable(self, entity_type: str) -> Dict[str, Any]:
        """
        Enable a Custom Entity.

        This call is idempotent: if the entity is already enabled the current
        snapshot is returned without error. To set the display name or feature
        flags use :meth:`custom_entity_configure` after enabling.

        >>> sg.custom_entity_enable("CustomEntity08")
        {
            "entity_type": "CustomEntity08",
            "enabled": True,
            "display_name": "Custom Entity08",
            "entity_config": {
                "enable_tasks": False,
                "enable_versions": False,
                "enable_publishes": False,
                "enable_detail_page": True,
                "include_in_search": False,
                "include_in_global_menu": True,
            }
        }

        :param str entity_type: The Custom Entity type to enable, in its singular
            CamelCase form (e.g. ``"CustomEntity08"``). Required.
        :returns: The entity config snapshot dict with ``entity_type``, ``enabled``,
            ``display_name``, and ``entity_config``.
        :rtype: dict
        :raises shotgun_api3.ShotgunError: if the entity type is invalid
            (fault code 104).
        """
        self.server_caps.ensure_custom_entity_config_support()

        return self._call_rpc("custom_entity_enable", {"entity_type": entity_type})

    def custom_entity_configure(
        self,
        entity_type: str,
        display_name: Optional[str] = None,
        entity_config: Optional[Dict[str, bool]] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Update an already-enabled Custom Entity's display name, feature flags
        and/or description.

        Only the keys present in ``entity_config`` are mutated; omitted flags
        keep their current values.

        >>> sg.custom_entity_configure("CustomEntity08", display_name="Episode")
        {
            "entity_type": "CustomEntity08",
            "enabled": True,
            "display_name": "Episode",
            "entity_config": {...}
        }

        :param str entity_type: The Custom Entity type to configure, in its singular
            CamelCase form (e.g. ``"CustomEntity08"``). The entity must already be
            enabled. Required.
        :param str display_name: Optional new display name for the entity.
        :param dict entity_config: Optional dict of feature flag booleans. Only the
            flags present are mutated; omitted flags are left unchanged. Keys and
            boolean values are passed through as-is. Recognized flags:
            ``enable_tasks``, ``enable_versions``, ``enable_publishes``,
            ``enable_detail_page``, ``include_in_search``, ``include_in_global_menu``.
        :param str description: Optional plain text description of the entity, up
            to 1000 Unicode characters. Line breaks are kept. An empty string
            clears the description. Requires the Custom Entity description feature
            to be turned on for the site. Otherwise the server rejects the key.
        :returns: The updated entity config snapshot dict with ``entity_type``,
            ``enabled``, ``display_name``, and ``entity_config``. It also includes
            ``description`` when the description feature is turned on.
        :rtype: dict
        :raises shotgun_api3.ShotgunError: if the entity type is invalid or not
            yet enabled (fault code 104), or if ``display_name``,
            ``entity_config`` or ``description`` is invalid, such as a blank
            display name, an unknown flag, a description that is too long or
            contains control characters, or a description sent while the
            feature is off (fault code 103).
        """
        self.server_caps.ensure_custom_entity_config_support()

        params = {"entity_type": entity_type}
        if display_name is not None:
            params["display_name"] = display_name
        if entity_config is not None:
            params["entity_config"] = entity_config
        if description is not None:
            params["description"] = description

        return self._call_rpc("custom_entity_configure", params)

    def custom_entity_disable(
        self, entity_type: str, force: bool = False
    ) -> Dict[str, Any]:
        """
        Disable a Custom Entity, clearing its feature flags.

        This call is idempotent: if the entity is already disabled the current
        snapshot is returned without error and the record guard is not checked.

        Disabling a Custom Entity that has existing records does **not** delete the
        data, but it does make the data inaccessible: the records will not appear in
        the UI, will not be returned via the API, and any fields on other entities
        that link to it become broken references. Because this is destructive in
        effect, the server refuses to disable an entity that still has records unless
        ``force`` is ``True``, and the error reports how many records were found.

        >>> sg.custom_entity_disable("CustomEntity08")
        {
            "entity_type": "CustomEntity08",
            "enabled": False,
            "display_name": "My Shots"
        }

        :param str entity_type: The Custom Entity type to disable, in its singular
            CamelCase form (e.g. ``"CustomEntity08"``). Required.
        :param bool force: Disable the entity even if it still has active records.
            Defaults to ``False``, which makes the call fail rather than render
            existing data unreachable. Only a literal ``True`` is accepted; any
            other truthy value is treated as ``False``.
        :returns: The entity config snapshot dict with ``enabled`` set to ``False``.
        :rtype: dict
        :raises shotgun_api3.ShotgunError: if the entity type is invalid
            (fault code 104), or if the entity has active records and ``force``
            was not set (fault code 104).
        """
        self.server_caps.ensure_custom_entity_config_support()

        params = {"entity_type": entity_type}
        if force is True:
            params["force"] = True

        return self._call_rpc("custom_entity_disable", params)

    def _build_opener(self, handler) -> urllib.request.OpenerDirector:
        """
        Build urllib2 opener with appropriate proxy handler.
        """
        handlers = []
        if self.__ca_certs:
            handlers.append(
                urllib.request.HTTPSHandler(
                    context=ssl.create_default_context(
                        cafile=self.__ca_certs,
                    ),
                ),
            )

        if self.config.proxy_handler:
            handlers.append(self.config.proxy_handler)

        if handler is not None:
            handlers.append(handler)
        return urllib.request.build_opener(*handlers)

    @classmethod
    def _get_certs_file(cls, ca_certs):
        """
        The following method tells the API where to look for
        certificate authorities certificates (we will be referring to these
        as CAC from now on). Here's how the Python API interacts with those.

        Auth and CRUD operations
        ========================
        These operations are executed with httplib2. httplib2 ships with a
        list of CACs instead of asking Python's ssl module for them.

        Upload/Downloads
        ================
        These operations are executed using urllib2. urllib2 asks a Python
        module called `ssl` for CACs. We have bundled certifi with the API
        so that we can be sure the certs are correct at the time of the API
        release. This does however mean when the certs change we must update
        the API to contain the latest certifi.
        This approach is preferable to not using certifi since, on Windows,
        ssl searches for CACs in the Windows Certificate Store, on
        Linux/macOS, it asks the OpenSSL library linked with Python for CACs.
        Depending on how Python was compiled for a given DCC, Python may be
        linked against the OpenSSL from the OS or a copy of OpenSSL distributed
        with the DCC. This impacts which versions of the certificates are
        available to Python, as an OS level OpenSSL will be aware of system
        wide certificates that have been added, while an OpenSSL that comes
        with a DCC is likely bundling a list of certificates that get update
        with each release and may not contain system wide certificates.

        Using custom CACs
        =================
        When a user requires a non-standard CAC, the SHOTGUN_API_CACERTS
        environment variable allows to provide an alternate location for
        the CACs.

        :param ca_certs: A default cert can be provided
        :return: The cert file path to use.
        """
        if ca_certs is not None:
            # certs were provided up front so use these
            return ca_certs
        elif "SHOTGUN_API_CACERTS" in os.environ:
            return os.environ.get("SHOTGUN_API_CACERTS")
        else:
            # No certs have been specifically provided fallback to using the
            # certs shipped with this API.
            # We bundle certifi with this API so that we have a higher chance
            # of using an uptodate certificate, rather than relying
            # on the certs that are bundled with Python or the OS in some cases.
            # However we can't use certifi.where() since that searches for the
            # cacert.pem file using the sys.path and this means that if another
            # copy of certifi can be found first, then it won't use ours.
            # So we manually generate the path to the cert, but still use certifi
            # to make it easier for updating the bundled cert with the API.
            cur_dir = os.path.dirname(os.path.abspath(__file__))
            # Now add the rest of the path to the cert file.
            cert_file = os.path.join(cur_dir, "lib", "certifi", "cacert.pem")
            return cert_file

    # Deprecated methods from old wrapper
    def schema(self, entity_type):
        """
        .. deprecated:: 3.0.0
           Use :meth:`~shotgun_api3.Shotgun.schema_field_read` instead.
        """
        raise ShotgunError(
            "Deprecated: use schema_field_read('%s') instead" % entity_type
        )

    def entity_types(self):
        """
        .. deprecated:: 3.0.0
           Use :meth:`~shotgun_api3.Shotgun.schema_entity_read` instead.
        """
        raise ShotgunError("Deprecated: use schema_entity_read() instead")

    # ========================================================================
    # RPC Functions

    def _call_rpc(
        self,
        method: str,
        params: Any,
        include_auth_params: bool = True,
        first: bool = False,
    ) -> Any:
        """
        Call the specified method on the Shotgun Server sending the supplied payload.
        """

        LOG.debug("Starting rpc call to %s with params %s" % (method, params))

        params = self._transform_outbound(params)
        payload = self._build_payload(
            method, params, include_auth_params=include_auth_params
        )
        encoded_payload = self._encode_payload(payload)

        req_headers = {
            "content-type": "application/json; charset=utf-8",
            "connection": "keep-alive",
        }

        if self.config.localized is True:
            req_headers["locale"] = "auto"

        attempt = 1
        while attempt <= self.MAX_ATTEMPTS:
            http_status, resp_headers, body = self._make_call(
                "POST",
                self.config.api_path,
                encoded_payload,
                req_headers,
            )

            LOG.debug("Completed rpc call to %s" % (method))

            try:
                self._parse_http_status(http_status)
            except ProtocolError as e:
                e.headers = resp_headers

                # We've seen some rare instances of PTR returning 502 for issues that
                # appear to be caused by something internal to PTR. We're going to
                # allow for limited retries for those specifically.
                if attempt != self.MAX_ATTEMPTS and e.errcode in [502, 504]:
                    LOG.debug("Got a 502 or 504 response. Waiting and retrying...")
                    time.sleep(float(attempt) * self.BACKOFF)
                    attempt += 1
                    continue
                elif e.errcode == 403:
                    # 403 is returned with custom error page when api access is blocked
                    e.errmsg += ": %s" % body
                raise
            else:
                break

        response = self._decode_response(resp_headers, body)
        self._response_errors(response)
        response = self._transform_inbound(response)

        if not isinstance(response, dict) or "results" not in response:
            return response

        results = response.get("results")
        if first and isinstance(results, list):
            return results[0]
        return results

    def _auth_params(self) -> Dict[str, Any]:
        """
        Return a dictionary of the authentication parameters being used.
        """
        # Used to authenticate HumanUser credentials
        if self.config.user_login and self.config.user_password:
            auth_params = {
                "user_login": str(self.config.user_login),
                "user_password": str(self.config.user_password),
            }
            if self.config.auth_token:
                auth_params["auth_token"] = str(self.config.auth_token)

        # Use script name instead
        elif self.config.script_name and self.config.api_key:
            auth_params = {
                "script_name": str(self.config.script_name),
                "script_key": str(self.config.api_key),
            }

        # Authenticate using session_id
        elif self.config.session_token:
            if self.server_caps.version and self.server_caps.version < (5, 3, 0):
                raise ShotgunError(
                    "Session token based authentication requires server version "
                    "5.3.0 or higher, server is %s" % (self.server_caps.version,)
                )

            auth_params = {"session_token": str(self.config.session_token)}

            # Request server side to raise exception for expired sessions.
            # This was added in as part of Shotgun 5.4.4
            if self.server_caps.version and self.server_caps.version > (5, 4, 3):
                auth_params["reject_if_expired"] = True

        else:
            raise ValueError("invalid auth params")

        if self.config.session_uuid:
            auth_params["session_uuid"] = self.config.session_uuid

        # Make sure sudo_as_login is supported by server version
        if self.config.sudo_as_login:
            if self.server_caps.version and self.server_caps.version < (5, 3, 12):
                raise ShotgunError(
                    "Option 'sudo_as_login' requires server version 5.3.12 or "
                    "higher, server is %s" % (self.server_caps.version,)
                )
            auth_params["sudo_as_login"] = self.config.sudo_as_login

        if self.config.extra_auth_params:
            auth_params.update(self.config.extra_auth_params)

        return auth_params

    def _sanitize_auth_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Given an authentication parameter dictionary, sanitize any sensitive
        information and return the sanitized dict copy.
        """
        sanitized_params = copy.copy(params)
        for k in ["user_password", "script_key", "session_token"]:
            if k in sanitized_params:
                sanitized_params[k] = "********"
        return sanitized_params

    def _build_payload(
        self, method: str, params, include_auth_params: bool = True
    ) -> Dict[str, Any]:
        """
        Build the payload to be send to the rpc endpoint.
        """
        if not method:
            raise ValueError("method is empty")

        call_params = []

        if include_auth_params:
            auth_params = self._auth_params()
            call_params.append(auth_params)

        if params:
            call_params.append(params)

        return {"method_name": method, "params": call_params}

    def _encode_payload(self, payload) -> bytes:
        """
        Encode the payload to a string to be passed to the rpc endpoint.

        The payload is json encoded as a unicode string if the content
        requires it. The unicode string is then encoded as 'utf-8' as it must
        be in a single byte encoding to go over the wire.
        """

        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _make_call(
        self, verb: str, path: str, body, headers: Optional[Dict[str, Any]]
    ) -> Tuple[Tuple[int, str], Dict[str, Any], str]:
        """
        Make an HTTP call to the server.

        Handles retry and failure.
        """

        attempt = 0
        req_headers = {}
        req_headers["user-agent"] = "; ".join(self._user_agents)
        if self.config.authorization:
            req_headers["Authorization"] = self.config.authorization

        req_headers.update(headers or {})
        body = body or None

        max_rpc_attempts = self.config.max_rpc_attempts
        rpc_attempt_interval = self.config.rpc_attempt_interval / 1000.0

        while attempt < max_rpc_attempts:
            attempt += 1
            try:
                return self._http_request(verb, path, body, req_headers)
            except ssl.SSLEOFError as e:
                # SG-34910 - EOF occurred in violation of protocol (_ssl.c:2426)
                # This issue seems to be related to proxy and keep alive.
                # It looks like, sometimes, the proxy drops the connection on
                # the TCP/TLS level despites the keep-alive. So we need to close
                # the connection and make a new attempt.
                LOG.debug("SSLEOFError: {}".format(e))
                self._close_connection()
                if attempt == max_rpc_attempts:
                    LOG.debug("Request failed.  Giving up after %d attempts." % attempt)
                    raise
            except (ssl.SSLError, ssl.CertificateError) as e:
                self._close_connection()
                if attempt == max_rpc_attempts:
                    LOG.debug("Request failed.  Giving up after %d attempts." % attempt)
                    raise
            except Exception as e:
                self._close_connection()
                LOG.debug(f"Request failed.  Reason: {e}", exc_info=True)
                raise

            LOG.debug(
                "Request failed, attempt %d of %d.  Retrying in %.2f seconds..."
                % (attempt, max_rpc_attempts, rpc_attempt_interval)
            )
            time.sleep(rpc_attempt_interval)

    def _http_request(
        self, verb: str, path: str, body, headers: Dict[str, Any]
    ) -> Tuple[Tuple[int, str], Dict[str, Any], str]:
        """
        Make the actual HTTP request.
        """
        url = urllib.parse.urlunparse(
            (self.config.scheme, self.config.server, path, None, None, None)
        )
        LOG.debug("Request is %s:%s" % (verb, url))
        LOG.debug("Request headers are %s" % headers)
        LOG.debug("Request body is %s" % body)

        conn = self._get_connection()
        # KeepaliveHttp picks the keepalive-enabled connection class itself, for
        # this request and for any redirect it follows.
        resp, content = conn.request(url, method=verb, body=body, headers=headers)
        # Record the idle-clock start only once the request has completed. A
        # request that raised must not refresh it, or the next call would reuse
        # a connection we have no evidence is alive.
        self._connection_last_used = time.monotonic()
        # http response code is handled else where
        http_status = (resp.status, resp.reason)
        resp_headers = dict((k.lower(), v) for k, v in resp.items())
        resp_body = content

        LOG.debug("Response status is %s %s" % http_status)
        LOG.debug("Response headers are %s" % resp_headers)
        LOG.debug("Response body is %s" % resp_body)

        return (http_status, resp_headers, resp_body)

    def _make_upload_request(
        self, request, opener: "urllib.request.OpenerDirector"
    ) -> "urllib.request._UrlopenRet":
        """
        Open the given request object, return the
        response, raises URLError on protocol errors.
        """
        try:
            result = opener.open(request)

        except urllib.error.HTTPError:
            raise
        return result

    def _parse_http_status(self, status: Tuple) -> None:
        """
        Parse the status returned from the http request.

        :param tuple status: Tuple of (code, reason).
        :raises: RuntimeError if the http status is non success.
        """
        error_code = status[0]
        errmsg = status[1]

        if status[0] >= 300:
            headers = "HTTP error from server"
            if status[0] == 503:
                errmsg = "Flow Production Tracking is currently down for maintenance or too busy to reply. Please try again later."
            raise ProtocolError(self.config.server, error_code, errmsg, headers)

        return

    def _decode_response(
        self, headers: Dict[str, Any], body: str
    ) -> Union[str, Dict[str, Any]]:
        """
        Decode the response from the server from the wire format to
        a python data structure.

        :param dict headers: Headers from the server.
        :param str body: Raw response body from the server.
        :returns: If the content-type starts with application/json or
            text/javascript the body is json decoded. Otherwise the raw body is
            returned.
        :rtype: str
        """
        if not body:
            return body

        ct = (headers.get("content-type") or "application/json").lower()

        if ct.startswith("application/json") or ct.startswith("text/javascript"):
            return self._json_loads(body)
        return body

    def _json_loads(self, body: str) -> Any:
        return json.loads(body)

    def _response_errors(self, sg_response):
        """
        Raise any API errors specified in the response.

        :raises ShotgunError: If the server response contains an exception.
        """

        # error code for authentication related problems
        ERR_AUTH = 102
        # error code when 2FA authentication is required but no 2FA token provided.
        ERR_2FA = 106
        # error code when SSO is activated on the site, preventing the use of username/password for authentication.
        ERR_SSO = 108
        # error code when Oxygen is activated on the site, preventing the use of username/password for authentication.
        ERR_OXYG = 110

        if isinstance(sg_response, dict) and sg_response.get("exception"):
            if sg_response.get("error_code") == ERR_AUTH:
                raise AuthenticationFault(
                    sg_response.get("message", "Unknown Authentication Error")
                )
            elif sg_response.get("error_code") == ERR_2FA:
                raise MissingTwoFactorAuthenticationFault(
                    sg_response.get("message", "Unknown 2FA Authentication Error")
                )
            elif sg_response.get("error_code") == ERR_SSO:
                raise UserCredentialsNotAllowedForSSOAuthenticationFault(
                    sg_response.get(
                        "message",
                        "Authentication using username/password is not "
                        "allowed for an SSO-enabled Flow Production Tracking site",
                    )
                )
            elif sg_response.get("error_code") == ERR_OXYG:
                raise UserCredentialsNotAllowedForOxygenAuthenticationFault(
                    sg_response.get(
                        "message",
                        "Authentication using username/password is not "
                        "allowed for an Autodesk Identity enabled Flow Production Tracking site",
                    )
                )
            else:
                # raise general Fault
                raise Fault(sg_response.get("message", "Unknown Error"))
        return

    def _visit_data(self, data: T, visitor) -> T:
        """
        Walk the data (simple python types) and call the visitor.
        """

        if not data:
            return data

        recursive = self._visit_data
        if isinstance(data, list):
            return [recursive(i, visitor) for i in data]  # type: ignore[return-value]

        if isinstance(data, tuple):
            return tuple(recursive(i, visitor) for i in data)  # type: ignore[return-value]

        if isinstance(data, dict):
            return dict((k, recursive(v, visitor)) for k, v in data.items())  # type: ignore[return-value]

        return visitor(data)

    def _transform_outbound(self, data: T) -> T:
        """
        Transform data types or values before they are sent by the client.

        - changes timezones
        - converts dates and times to strings
        """

        if self.config.convert_datetimes_to_utc:

            def _change_tz(value):
                if value.tzinfo is None:
                    value = value.replace(tzinfo=SG_TIMEZONE.local)
                return value.astimezone(SG_TIMEZONE.utc)

        else:
            _change_tz = None

        local_now = datetime.datetime.now()

        def _outbound_visitor(value):

            if isinstance(value, datetime.datetime):
                if _change_tz:
                    value = _change_tz(value)

                return value.strftime("%Y-%m-%dT%H:%M:%SZ")

            if isinstance(value, datetime.date):
                # existing code did not tz transform dates.
                return value.strftime("%Y-%m-%d")

            if isinstance(value, datetime.time):
                value = local_now.replace(
                    hour=value.hour,
                    minute=value.minute,
                    second=value.second,
                    microsecond=value.microsecond,
                )
                if _change_tz:
                    value = _change_tz(value)
                return value.strftime("%Y-%m-%dT%H:%M:%SZ")

            return value

        return self._visit_data(data, _outbound_visitor)

    def _transform_inbound(self, data: T) -> T:
        """
        Transforms data types or values after they are received from the server.
        """
        # NOTE: The time zone is removed from the time after it is transformed
        # to the local time, otherwise it will fail to compare to datetimes
        # that do not have a time zone.
        if self.config.convert_datetimes_to_utc:

            def _change_tz(x):
                return x.replace(tzinfo=SG_TIMEZONE.utc).astimezone(SG_TIMEZONE.local)

        else:
            _change_tz = None

        def _inbound_visitor(value):
            if isinstance(value, str):
                if len(value) == 20 and self._DATE_TIME_PATTERN.match(value):
                    try:
                        value = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
                    except ValueError:
                        return value
                    if _change_tz:
                        return _change_tz(value)
                    return value

            return value

        return self._visit_data(data, _inbound_visitor)

    # ========================================================================
    # Connection Functions

    def _get_connection(self) -> Http:
        """
        Return the current connection or creates a new connection to the current server.

        A cached connection that has been idle for longer than
        ``config.max_connection_idle_secs`` is closed and recreated instead of
        being reused, since the peer may have silently dropped the TCP session.
        """
        if self._connection is not None:
            if self._is_connection_stale():
                LOG.debug(
                    "Connection has been idle for more than %s seconds, "
                    "closing it and reconnecting."
                    % self.config.max_connection_idle_secs
                )
                # _close_connection() resets self._connection to None, so this
                # falls through to build a replacement below. httplib2 opens the
                # new socket lazily on the next request.
                self._close_connection()
            else:
                return self._connection

        if self.config.proxy_server:
            pi = ProxyInfo(
                socks.PROXY_TYPE_HTTP,
                self.config.proxy_server,
                self.config.proxy_port,
                proxy_user=self.config.proxy_user,
                proxy_pass=self.config.proxy_pass,
            )
            self._connection = KeepaliveHttp(
                timeout=self.config.timeout_secs,
                ca_certs=self.__ca_certs,
                proxy_info=pi,
            )
        else:
            self._connection = KeepaliveHttp(
                timeout=self.config.timeout_secs,
                ca_certs=self.__ca_certs,
                proxy_info=None,
            )

        return self._connection

    def _is_connection_stale(self) -> bool:
        """
        Return True if the cached connection has been idle long enough that it
        should be replaced rather than reused.
        """
        max_idle = self.config.max_connection_idle_secs
        if not max_idle:
            return False

        # A connection that was created but never used successfully has no
        # recorded idle time, so there is nothing to expire.
        if self._connection_last_used is None:
            return False

        return (time.monotonic() - self._connection_last_used) >= max_idle

    def _close_connection(self) -> None:
        """
        Close the current connection.
        """
        self._connection_last_used = None

        if self._connection is None:
            return

        for conn in self._connection.connections.values():
            try:
                conn.close()
            except Exception:
                pass
        self._connection.connections.clear()
        self._connection = None
        return

    # ========================================================================
    # Utility

    def _parse_records(self, records: List) -> List:
        """
        Parse 'records' returned from the api to do local modifications:

        - Insert thumbnail urls
        - Insert local file paths.
        - Revert &lt; html entities that may be the result of input sanitization
          mechanisms back to a litteral < character.

        :param records: List of records (dicts) to process or a single record.

        :returns: A list of the records processed.
        """

        if not records:
            return []

        if not isinstance(records, (list, tuple)):
            records = [
                records,
            ]

        for rec in records:
            # skip results that aren't entity dictionaries
            if not isinstance(rec, dict):
                continue

            # iterate over each item and check each field for possible injection
            for k, v in rec.items():
                if not v:
                    continue

                # Check for html entities in strings
                if isinstance(v, str):
                    rec[k] = rec[k].replace("&lt;", "<")

                # check for thumbnail for older version (<3.3.0) of shotgun
                if (
                    k == "image"
                    and self.server_caps.version
                    and self.server_caps.version < (3, 3, 0)
                ):
                    rec["image"] = self._build_thumb_url(rec["type"], rec["id"])
                    continue

                if (
                    isinstance(v, dict)
                    and v.get("link_type") == "local"
                    and self.client_caps.local_path_field in v
                ):
                    local_path = v[self.client_caps.local_path_field]
                    v["local_path"] = local_path
                    v["url"] = "file://%s" % (local_path or "",)

        return records

    def _build_thumb_url(self, entity_type: str, entity_id: int) -> str:
        """
        Return the URL for the thumbnail of an entity given the entity type and the entity id.

        Note: This makes a call to the server for every thumbnail.

        :param entity_type: Entity type the id is for.
        :param entity_id: id of the entity to get the thumbnail for.
        :returns: Fully qualified url to the thumbnail.
        """
        # Example response from the end point
        # curl "https://foo.com/upload/get_thumbnail_url?entity_type=Version&entity_id=1"
        # 1
        # /files/0000/0000/0012/232/shot_thumb.jpg.jpg
        entity_info = {
            "e_type": urllib.parse.quote(entity_type),
            "e_id": urllib.parse.quote(str(entity_id)),
        }
        url = (
            "/upload/get_thumbnail_url?"
            + "entity_type=%(e_type)s&entity_id=%(e_id)s" % entity_info
        )

        body = self._make_call("GET", url, None, None)[2]

        code, thumb_url = body.splitlines()
        code = int(code)

        # code of 0 means error, second line is the error code
        if code == 0:
            raise ShotgunError(thumb_url)

        if code == 1:
            return urllib.parse.urlunparse(
                (
                    self.config.scheme,
                    self.config.server,
                    thumb_url.strip(),
                    None,
                    None,
                    None,
                )
            )

        # Comments in prev version said we can get this sometimes.
        raise RuntimeError("Unknown code %s %s" % (code, thumb_url))

    def _dict_to_list(
        self,
        d: Optional[Dict[str, Any]],
        key_name: str = "field_name",
        value_name: str = "value",
        extra_data=None,
    ) -> List[Dict[str, Any]]:
        """
        Utility function to convert a dict into a list dicts using the key_name and value_name keys.

        e.g. d {'foo' : 'bar'} changed to [{'field_name':'foo', 'value':'bar'}]

        Any dictionary passed in via extra_data will be merged into the resulting dictionary.
        e.g. d as above and extra_data of {'foo': {'thing1': 'value1'}} changes into
        [{'field_name': 'foo', 'value': 'bar', 'thing1': 'value1'}]
        """
        ret = []
        for k, v in (d or {}).items():
            d = {key_name: k, value_name: v}
            d.update((extra_data or {}).get(k, {}))
            ret.append(d)
        return ret

    def _dict_to_extra_data(
        self, d: Optional[Dict[str, Any]], key_name="value"
    ) -> Dict[str, Any]:
        """
        Utility function to convert a dict into a dict compatible with the extra_data arg
        of _dict_to_list.

        e.g. d {'foo' : 'bar'} changed to {'foo': {"value": 'bar'}]
        """
        return dict([(k, {key_name: v}) for (k, v) in (d or {}).items()])

    def _upload_file_to_storage(self, path: str, storage_url: str) -> None:
        """
        Internal function to upload an entire file to the Cloud storage.

        :param str path: Full path to an existing non-empty file on disk to upload.
        :param str storage_url: Target URL for the uploaded file.
        """
        filename = os.path.basename(path)

        fd = open(path, "rb")
        try:
            content_type = mimetypes.guess_type(filename)[0]
            content_type = content_type or "application/octet-stream"
            file_size = os.fstat(fd.fileno())[stat.ST_SIZE]
            self._upload_data_to_storage(fd, content_type, file_size, storage_url)
        finally:
            fd.close()

        LOG.debug("File uploaded to Cloud storage: %s", filename)

    def _multipart_upload_file_to_storage(
        self, path: str, upload_info: Dict[str, Any]
    ) -> None:
        """
        Internal function to upload a file to the Cloud storage in multiple parts.

        :param str path: Full path to an existing non-empty file on disk to upload.
        :param dict upload_info: Contains details received from the server, about the upload.
        """

        fd = open(path, "rb")
        try:
            content_type = mimetypes.guess_type(path)[0]
            content_type = content_type or "application/octet-stream"
            file_size = os.fstat(fd.fileno())[stat.ST_SIZE]
            filename = os.path.basename(path)

            etags = []
            part_number = 1
            bytes_read = 0
            chunk_size = self._MULTIPART_UPLOAD_CHUNK_SIZE
            while bytes_read < file_size:
                data = fd.read(chunk_size)
                data_size = len(data)
                # keep data as a stream so that we don't need to worry how it was
                # encoded.
                data = io.BytesIO(data)
                bytes_read += data_size
                part_url = self._get_upload_part_link(
                    upload_info, filename, part_number
                )
                etags.append(
                    self._upload_data_to_storage(
                        data, content_type, data_size, part_url
                    )
                )
                part_number += 1

            self._complete_multipart_upload(upload_info, filename, etags)
        finally:
            fd.close()

        LOG.debug("File uploaded in multiple parts to Cloud storage: %s", path)

    def _get_upload_part_link(
        self, upload_info: Dict[str, Any], filename: str, part_number: int
    ) -> str:
        """
        Internal function to get the url to upload the next part of a file to the
        Cloud storage, in a multi-part upload process.

        :param dict upload_info: Contains details received from the server, about the upload.
        :param str filename: Name of the file for which we want the link.
        :param int part_number: Part number for the link.
        :returns: upload url.
        :rtype: str
        """
        params = {
            "upload_type": upload_info["upload_type"],
            "filename": filename,
            "timestamp": upload_info["timestamp"],
            "upload_id": upload_info["upload_id"],
            "part_number": part_number,
        }

        url = urllib.parse.urlunparse(
            (
                self.config.scheme,
                self.config.server,
                "/upload/api_get_upload_link_for_part",
                None,
                None,
                None,
            )
        )
        result = self._send_form(url, params)

        # Response is of the form: 1\n<url> (for success) or 0\n (for failure).
        # In case of success, we know we the second line of the response contains the
        # requested URL.
        if not result.startswith("1"):
            raise ShotgunError("Unable get upload part link: %s" % result)

        LOG.debug("Got next upload link from server for multipart upload.")
        return result.split("\n", 2)[1]

    def _upload_data_to_storage(
        self, data: BinaryIO, content_type: str, size: int, storage_url: str
    ) -> str:
        """
        Internal function to upload data to Cloud storage.

        :param stream data: Contains details received from the server, about the upload.
        :param str content_type: Content type of the data stream.
        :param int size: Number of bytes in the data stream.
        :param str storage_url: Target URL for the uploaded file.
        :returns: upload url.
        :rtype: str
        """

        attempt = 1
        while attempt <= self.MAX_ATTEMPTS:
            try:
                opener = self._build_opener(urllib.request.HTTPHandler)

                request = urllib.request.Request(storage_url, data=data)
                request.add_header("Content-Type", content_type)
                request.add_header("Content-Length", size)
                request.get_method = lambda: "PUT"
                result = self._make_upload_request(request, opener)

                LOG.debug("Completed request to %s" % request.get_method())

            except urllib.error.HTTPError as e:
                if attempt != self.MAX_ATTEMPTS and e.code in [500, 503]:
                    LOG.debug("Got a %s response. Waiting and retrying..." % e.code)
                    time.sleep(float(attempt) * self.BACKOFF)
                    attempt += 1
                    continue
                elif e.code in [500, 503]:
                    raise ShotgunError(
                        "Got a %s response when uploading to %s: %s"
                        % (e.code, storage_url, e)
                    )
                else:
                    raise ShotgunError(
                        "Unanticipated error occurred uploading to %s: %s"
                        % (storage_url, e)
                    )
            except urllib.error.URLError as e:
                LOG.debug("Got a '%s' response. Waiting and retrying..." % e)
                time.sleep(float(attempt) * self.BACKOFF)
                attempt += 1
                continue
            else:
                break
        else:
            raise ShotgunError("Max attempts limit reached.")

        etag = result.info()["Etag"]
        LOG.debug("Part upload completed successfully.")
        return etag

    def _complete_multipart_upload(
        self, upload_info: Dict[str, Any], filename: str, etags: Iterable[str]
    ) -> None:
        """
        Internal function to complete a multi-part upload to the Cloud storage.

        :param dict upload_info: Contains details received from the server, about the upload.
        :param str filename: Name of the file for which we want to complete the upload.
        :param tuple etags: Contains the etag of each uploaded file part.
        """

        params = {
            "upload_type": upload_info["upload_type"],
            "filename": filename,
            "timestamp": upload_info["timestamp"],
            "upload_id": upload_info["upload_id"],
            "etags": ",".join(etags),
        }

        url = urllib.parse.urlunparse(
            (
                self.config.scheme,
                self.config.server,
                "/upload/api_complete_multipart_upload",
                None,
                None,
                None,
            )
        )
        result = self._send_form(url, params)

        # Response is of the form: 1\n or 0\n to indicate success or failure of the call.
        if not result.startswith("1"):
            raise ShotgunError("Unable get upload part link: %s" % result)

    def _requires_direct_s3_upload(
        self, entity_type: str, field_name: Optional[str]
    ) -> bool:
        """
        Internal function that determines if an entity_type + field_name combination
        should be uploaded to cloud storage.

        The info endpoint should return `s3_enabled_upload_types` which contains an object like the following:
            {
                'Version': ['sg_uploaded_movie'],
                'Attachment': '*',
                '*': ['this_file']
            }

        :param str entity_type: The entity type of the file being uploaded.
        :param str field_name: The matching field name for the file being uploaded.

        :returns: Whether the field + entity type combination should be uploaded to cloud storage.
        :rtype: bool
        """
        supported_s3_types = self.server_info.get("s3_enabled_upload_types") or {}
        supported_fields = supported_s3_types.get(entity_type) or []
        supported_star_fields = supported_s3_types.get("*") or []
        # If direct uploads are enabled
        if self.server_info.get("s3_direct_uploads_enabled", False):
            # If field_name is part of a supported entity_type
            if field_name in supported_fields or field_name in supported_star_fields:
                return True
            # If supported_fields is a string or a list with *
            if isinstance(supported_fields, list) and "*" in supported_fields:
                return True
            elif supported_fields == "*":
                return True
            # If supported_star_fields is a list containing * or * as a string
            if isinstance(supported_star_fields, list) and "*" in supported_star_fields:
                return True
            elif supported_star_fields == "*":
                return True
            # Support direct upload for old versions of shotgun
            return entity_type == "Version" and field_name == "sg_uploaded_movie"
        else:
            return False

    def _send_form(self, url: str, params: Dict[str, Any]) -> str:
        """
        Utility function to send a Form to Shotgun and process any HTTP errors that
        could occur.

        :param url: endpoint where the form is sent.
        :param params: form data
        :returns: result from the server.
        """

        params.update(self._auth_params())

        attempt = 1
        while attempt <= self.MAX_ATTEMPTS:
            # Perform the request
            try:
                opener = self._build_opener(FormPostHandler)
                resp = opener.open(url, params)
                result = resp.read()
                # response headers are in str(resp.info()).splitlines()
            except urllib.error.URLError as e:
                LOG.debug("Got a %s response. Waiting and retrying..." % e)
                time.sleep(float(attempt) * self.BACKOFF)
                attempt += 1
                continue
            except urllib.error.HTTPError as e:
                if e.code == 500:
                    raise ShotgunError(
                        "Server encountered an internal error. "
                        "\n%s\n(%s)\n%s\n\n"
                        % (url, self._sanitize_auth_params(params), e)
                    )
                else:
                    raise ShotgunError("Unanticipated error occurred %s" % (e))

            if isinstance(result, bytes):
                result = result.decode("utf-8")

            return result
        else:
            raise ShotgunError("Max attempts limit reached.")


# Helpers from the previous API, left as is.
# Based on http://code.activestate.com/recipes/146306/
class FormPostHandler(urllib.request.BaseHandler):
    """
    Handler for multipart form data
    """

    handler_order = urllib.request.HTTPHandler.handler_order - 10  # needs to run first

    def http_request(self, request):
        data = request.data
        if data is not None and not isinstance(data, str):
            files = []
            params = []
            for key, value in data.items():
                if isinstance(value, io.IOBase):
                    files.append((key, value))
                else:
                    params.append((key, value))
            if not files:
                data = urllib.parse.urlencode(params, True).encode("utf-8")
                # sequencing on
            else:
                boundary, data = self.encode(params, files)
                content_type = "multipart/form-data; boundary=%s" % boundary
                request.add_unredirected_header("Content-Type", content_type)
            request.data = data

        return request

    def encode(self, params, files, boundary=None, buffer=None):
        if boundary is None:
            # Per https://stackoverflow.com/a/27174474
            # use a random string as the boundary if none was provided --
            # use uuid since mimetools no longer exists in Python 3.
            # We'll do this across both python 2/3 rather than add more branching.
            boundary = uuid.uuid4()
        if buffer is None:
            buffer = io.BytesIO()
        for key, value in params:
            if isinstance(key, bytes):
                key = key.decode("utf-8")

            if isinstance(value, bytes):
                value = value.decode("utf-8")
            elif not isinstance(value, str):
                # If value is not a string (e.g. int) cast to text
                value = str(value)

            # The boundary delimiter can't appear inside a part's content.
            if f"--{boundary}" in value:
                raise ValueError("Form field %r contains the multipart boundary" % key)
            key = _escape_multipart_name(key)

            buffer.write(f"--{boundary}\r\n".encode("utf-8"))
            buffer.write(
                f'Content-Disposition: form-data; name="{key}"'.encode("utf-8")
            )
            buffer.write(f"\r\n\r\n{value}\r\n".encode("utf-8"))
        for key, fd in files:
            # On Windows, it's possible that we were forced to open a file
            # with non-ascii characters as unicode. In that case, we need to
            # encode it as a utf-8 string to remove unicode from the equation.
            # If we don't, the mix of unicode and strings going into the
            # buffer can cause UnicodeEncodeErrors to be raised.
            filename = (
                fd.name.decode("utf-8") if isinstance(fd.name, bytes) else fd.name
            )
            filename = re.split(r"[/\\]", filename)[-1]
            if isinstance(key, bytes):
                key = key.decode("utf-8")

            content_type = mimetypes.guess_type(filename)[0]
            content_type = content_type or "application/octet-stream"
            file_size = os.fstat(fd.fileno())[stat.ST_SIZE]
            buffer.write(f"--{boundary}\r\n".encode("utf-8"))
            c_dis = 'Content-Disposition: form-data; name="%s"; filename="%s"%s'
            content_disposition = c_dis % (
                _escape_multipart_name(key),
                _escape_multipart_name(filename),
                "\r\n",
            )
            buffer.write(content_disposition.encode("utf-8"))
            buffer.write(f"Content-Type: {content_type}\r\n".encode("utf-8"))
            buffer.write(f"Content-Length: {file_size}\r\n".encode("utf-8"))

            buffer.write(b"\r\n")
            fd.seek(0)
            shutil.copyfileobj(fd, buffer)
            buffer.write(b"\r\n")
        buffer.write(f"--{boundary}--\r\n\r\n".encode("utf-8"))
        buffer = buffer.getvalue()
        return boundary, buffer

    def https_request(self, request):
        return self.http_request(request)


def _escape_multipart_name(name: str) -> str:
    """
    Encode a multipart field name or file name the way browsers do (WHATWG
    multipart/form-data encoding): CR, LF and double quotes are percent-encoded.
    """
    return name.replace("\r", "%0D").replace("\n", "%0A").replace('"', "%22")


def _translate_filters(filters: Union[List, Tuple], filter_operator) -> Dict[str, Any]:
    """
    Translate filters params into data structure expected by rpc call.
    """
    wrapped_filters = {"filter_operator": filter_operator or "all", "filters": filters}

    return _translate_filters_dict(wrapped_filters)


def _translate_filters_dict(sg_filter: Dict[str, Any]) -> Dict[str, Any]:
    new_filters = {}
    filter_operator = sg_filter.get("filter_operator")

    if filter_operator == "all" or filter_operator == "and":
        new_filters["logical_operator"] = "and"
    elif filter_operator == "any" or filter_operator == "or":
        new_filters["logical_operator"] = "or"
    else:
        raise ShotgunError("Invalid filter_operator %s" % filter_operator)

    if not isinstance(sg_filter["filters"], (list, tuple)):
        raise ShotgunError(
            "Invalid filters, expected a list or a tuple, got %s" % sg_filter["filters"]
        )

    new_filters["conditions"] = _translate_filters_list(sg_filter["filters"])

    return new_filters


def _translate_filters_list(filters):
    conditions = []

    for sg_filter in filters:
        if isinstance(sg_filter, (list, tuple)):
            conditions.append(_translate_filters_simple(sg_filter))
        elif isinstance(sg_filter, dict):
            conditions.append(_translate_filters_dict(sg_filter))
        else:
            raise ShotgunError(
                "Invalid filters, expected a list, tuple or dict, got %s" % sg_filter
            )

    return conditions


def _translate_filters_simple(sg_filter):
    condition = {"path": sg_filter[0], "relation": sg_filter[1]}

    values = sg_filter[2:]
    if len(values) == 1 and isinstance(values[0], (list, tuple)):
        values = values[0]

    # Payload optimization: Do not send a full object
    # just send the `type` and `id` when combining related queries
    global SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION
    if (
        not SHOTGUN_API_DISABLE_ENTITY_OPTIMIZATION
        and condition["path"] != "id"
        and condition["relation"] in ["is", "is_not", "in", "not_in"]
        and isinstance(values[0], dict)
    ):
        values = [_optimize_filter_field(v) for v in values]

    condition["values"] = values

    return condition


def _version_str(version) -> str:
    """
    Convert a tuple of int's to a '.' separated str.
    """
    return ".".join(map(str, version))


def _optimize_filter_field(
    field_value: Union[Dict[str, Any], List], recursive: bool = True
) -> Union[Dict, List]:
    """
    For an FPT entity, returns a new dictionary with only the type,
    id, and other allowed keys.
    If case of any processing error, the original dictionary is returned.

    At least `type` and `id` keys are required to do the optimization
    """
    allowed_keys = {
        "id",
        "type",
        "url",
        "name",
        "content_type",
        "local_path",
        "storage",
        "relative_path",
    }
    if isinstance(field_value, dict) and "id" in field_value and "type" in field_value:
        return {key: field_value[key] for key in allowed_keys if key in field_value}

    elif recursive and isinstance(field_value, list):
        return [_optimize_filter_field(fv, recursive=False) for fv in field_value]

    return field_value
