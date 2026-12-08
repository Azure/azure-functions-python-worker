# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import unittest

import tests.protos as protos

from datetime import datetime
from http.cookies import SimpleCookie

from azure_functions_runtime_v1.bindings.datumdef import (
    Datum,
    datum_as_proto,
    parse_cookie_attr_expires,
    parse_cookie_attr_same_site,
    parse_to_rpc_http_cookie_list,
)
from azure_functions_runtime_v1.bindings.generic import GenericBinding
from azure_functions_runtime_v1.bindings.nullable_converters import (
    to_nullable_bool,
    to_nullable_double,
    to_nullable_string,
    to_nullable_timestamp,
)


class TestDatumDef(unittest.TestCase):
    def test_generic_boolean_serialization(self):
        for value in (True, False):
            with self.subTest(value=value):
                datum = GenericBinding.encode(value, expected_type=None)
                self.assertEqual(datum.type, 'bool')
                self.assertIs(datum.value, value)
                result = datum_as_proto(datum, protos)
                self.assertEqual(result.WhichOneof('data'), 'int')
                self.assertEqual(result.int, int(value))

    def test_generic_integer_serialization(self):
        for value in (0, 1, -42, 42):
            with self.subTest(value=value):
                datum = GenericBinding.encode(value, expected_type=None)
                self.assertEqual(datum.type, 'int')
                result = datum_as_proto(datum, protos)
                self.assertEqual(result.WhichOneof('data'), 'int')
                self.assertEqual(result.int, value)

    def test_parse_cookie_attr_expires_none(self):
        self.assertEqual(parse_cookie_attr_expires({"expires": None}), None)

    def test_parse_cookie_attr_expires_zero_length(self):
        self.assertEqual(parse_cookie_attr_expires({"expires": ""}), None)

    def test_parse_cookie_attr_expires_valid(self):
        self.assertEqual(parse_cookie_attr_expires(
            {"expires": "Thu, 12 Jan 2017 13:55:08 GMT"}),
            datetime.strptime("Thu, 12 Jan 2017 13:55:08 GMT",
                              "%a, %d %b %Y %H:%M:%S GMT"))

    def test_parse_cookie_attr_expires_value_error(self):
        with self.assertRaises(ValueError):
            parse_cookie_attr_expires(
                {"expires": "Thu, 12 Jan 2017 13:550:08 GMT"})

    def test_parse_cookie_attr_expires_overflow_error(self):
        with self.assertRaises(ValueError):
            parse_cookie_attr_expires(
                {"expires": "Thu, 12 Jan 9999999999999999 13:55:08 GMT"})

    def test_parse_cookie_attr_same_site_default(self):
        self.assertEqual(parse_cookie_attr_same_site(
            {}, protos),
            getattr(protos.RpcHttpCookie.SameSite, "None"))

    def test_parse_cookie_attr_same_site_lax(self):
        self.assertEqual(parse_cookie_attr_same_site(
            {'samesite': 'lax'}, protos),
            getattr(protos.RpcHttpCookie.SameSite, "Lax"))

    def test_parse_cookie_attr_same_site_strict(self):
        self.assertEqual(parse_cookie_attr_same_site(
            {'samesite': 'strict'}, protos),
            getattr(protos.RpcHttpCookie.SameSite, "Strict"))

    def test_parse_cookie_attr_same_site_explicit_none(self):
        self.assertEqual(parse_cookie_attr_same_site(
            {'samesite': 'none'}, protos),
            getattr(protos.RpcHttpCookie.SameSite, "ExplicitNone"))

    def test_parse_to_rpc_http_cookie_list_none(self):
        self.assertEqual(parse_to_rpc_http_cookie_list(None, protos), None)

    def test_host_only_cookie_omits_domain(self):
        cookie = SimpleCookie()
        cookie.load(
            '__Host-test=value; Path=/; Secure; HttpOnly; SameSite=Lax')

        rpc_cookie = parse_to_rpc_http_cookie_list([cookie], protos)[0]

        self.assertEqual(rpc_cookie.name, '__Host-test')
        self.assertEqual(rpc_cookie.value, 'value')
        self.assertFalse(rpc_cookie.HasField('domain'))
        self.assertEqual(rpc_cookie.path.value, '/')
        self.assertTrue(rpc_cookie.secure.value)
        self.assertTrue(rpc_cookie.http_only.value)
        self.assertEqual(rpc_cookie.same_site,
                         protos.RpcHttpCookie.SameSite.Lax)

        restored = protos.RpcHttpCookie.FromString(
            rpc_cookie.SerializeToString())
        self.assertEqual(restored, rpc_cookie)
        self.assertFalse(restored.HasField('domain'))

    def test_cookie_domain_variants(self):
        cases = (
            ('', None),
            ('; Domain=', None),
            ('; Domain=""', None),
            ('; Domain=example.com', 'example.com'),
            ('; Domain=.example.com', '.example.com'),
            ('; Domain=localhost', 'localhost'),
            ('; Domain=0', '0'),
        )
        for attribute, domain in cases:
            with self.subTest(attribute=attribute):
                cookie = SimpleCookie('session=value' + attribute)
                rpc_cookies = parse_to_rpc_http_cookie_list([cookie], protos)
                self.assertEqual(len(rpc_cookies), 1)
                rpc_cookie = protos.RpcHttpCookie.FromString(
                    rpc_cookies[0].SerializeToString())
                self.assertEqual(rpc_cookie.name, 'session')
                self.assertEqual(rpc_cookie.value, 'value')
                self.assertEqual(rpc_cookie.HasField('domain'),
                                 domain is not None)
                if domain is not None:
                    self.assertEqual(rpc_cookie.domain.value, domain)

    def test_mixed_cookie_domains_preserve_same_name(self):
        host_only = SimpleCookie('session=host; Path=/')
        domain_cookie = SimpleCookie(
            'session=domain; Domain=example.com; Path=/')
        for cookies in ([host_only, domain_cookie],
                [domain_cookie, host_only]):
            with self.subTest(first_value=cookies[0]['session'].value):
                rpc_cookies = parse_to_rpc_http_cookie_list(cookies, protos)
                self.assertEqual(len(rpc_cookies), 2)
                for source, rpc_cookie in zip(cookies, rpc_cookies):
                    self.assertEqual(rpc_cookie.name, 'session')
                    self.assertEqual(rpc_cookie.value, source['session'].value)
                    self.assertEqual(rpc_cookie.path.value, '/')
                    self.assertEqual(rpc_cookie.HasField('domain'),
                                     source is domain_cookie)
                    if source is domain_cookie:
                        self.assertEqual(
                            rpc_cookie.domain.value, 'example.com')

    def test_host_only_deletion_cookie_preserves_fields(self):
        for attribute in ('', '; Domain=', '; Domain=""'):
            with self.subTest(attribute=attribute):
                cookie = SimpleCookie(
                    'session=; Path=/; Secure; HttpOnly; SameSite=Lax; '
                    'Max-Age=0' + attribute)
                rpc_cookies = parse_to_rpc_http_cookie_list([cookie], protos)
                self.assertEqual(len(rpc_cookies), 1)
                rpc_cookie = protos.RpcHttpCookie.FromString(
                    rpc_cookies[0].SerializeToString())
                self.assertEqual(rpc_cookie.name, 'session')
                self.assertEqual(rpc_cookie.value, '')
                self.assertFalse(rpc_cookie.HasField('domain'))
                self.assertEqual(rpc_cookie.path.value, '/')
                self.assertTrue(rpc_cookie.secure.value)
                self.assertTrue(rpc_cookie.http_only.value)
                self.assertEqual(rpc_cookie.same_site,
                                 protos.RpcHttpCookie.SameSite.Lax)
                self.assertTrue(rpc_cookie.HasField('max_age'))
                self.assertEqual(rpc_cookie.max_age.value, 0)

    def test_parse_to_rpc_http_cookie_list_valid(self):
        headers = [
            'foo=bar; Path=/some/path; Secure; HttpOnly; Domain=123; '
            'SameSite=Lax; Max-Age=12345; Expires=Thu, 12 Jan 2017 13:55:08 '
            'GMT;',
            'foo2=bar; Path=/some/path2; Secure; HttpOnly; Domain=123; '
            'SameSite=Lax; Max-Age=12345; Expires=Thu, 12 Jan 2017 13:55:08 '
            'GMT;']

        cookies = SimpleCookie('\r\n'.join(headers))

        cookie1 = protos.RpcHttpCookie(name="foo",
                                       value="bar",
                                       domain=to_nullable_string("123",
                                                                 "cookie.domain",
                                                                 protos),
                                       path=to_nullable_string("/some/path",
                                                               "cookie.path",
                                                               protos),
                                       expires=to_nullable_timestamp(
                                           parse_cookie_attr_expires(
                                               {
                                                   "expires": "Thu, "
                                                              "12 Jan 2017 13:55:08"
                                                              " GMT"}),
                                           'cookie.expires',
                                           protos),
                                       secure=to_nullable_bool(
                                           bool("True"),
                                           'cookie.secure',
                                           protos),
                                       http_only=to_nullable_bool(
                                           bool("True"),
                                           'cookie.httpOnly',
                                           protos),
                                       same_site=parse_cookie_attr_same_site(
                                           {"samesite": "Lax"},
                                           protos),
                                       max_age=to_nullable_double(
                                           12345,
                                           'cookie.maxAge',
                                           protos))

        cookie2 = protos.RpcHttpCookie(name="foo2",
                                       value="bar",
                                       domain=to_nullable_string("123",
                                                                 "cookie.domain",
                                                                 protos),
                                       path=to_nullable_string("/some/path2",
                                                               "cookie.path",
                                                               protos),
                                       expires=to_nullable_timestamp(
                                           parse_cookie_attr_expires(
                                               {
                                                   "expires": "Thu, "
                                                              "12 Jan 2017 13:55:08"
                                                              " GMT"}),
                                           'cookie.expires',
                                           protos),
                                       secure=to_nullable_bool(
                                           bool("True"),
                                           'cookie.secure',
                                           protos),
                                       http_only=to_nullable_bool(
                                           bool("True"),
                                           'cookie.httpOnly',
                                           protos),
                                       same_site=parse_cookie_attr_same_site(
                                           {"samesite": "Lax"},
                                           protos),
                                       max_age=to_nullable_double(
                                           12345,
                                           'cookie.maxAge',
                                           protos))

        rpc_cookies = parse_to_rpc_http_cookie_list([cookies], protos)
        self.assertEqual(cookie1, rpc_cookies[0])
        self.assertEqual(cookie2, rpc_cookies[1])

    def test_parse_to_rpc_http_cookie_list_no_cookie(self):
        datum = Datum(
            type='http',
            value=dict(
                status_code=None,
                headers=None,
                body=None,
            )
        )

        self.assertIsNone(
            parse_to_rpc_http_cookie_list(datum.value.get('cookies'), protos))
