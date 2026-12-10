#!/usr/bin/env python3
"""Adds OpenTelemetry distributed tracing to an OAI CN5G v2.2.1 network function source tree.

The OAI NFs are C++17 programs whose SBI stack is:
  * server: nghttp2-asio HTTP/2 (`server.handle(pattern, cb)` + `request.on_data(cb)`);
  * client: one shared class, `oai::http::http_client::send_http_request` (cpr/libcurl);
  * AMF/SMF: ITTI task threads, so the trace context must travel inside ITTI messages;
  * SMF: PFCP over UDP, request and response handled on different threads.

The changes are small, mechanical and deliberately NOT a copy of the free5GC Go instrumentation:
  1. http_client.cpp   client span + W3C traceparent/tracestate/baggage injection around every SBI request
  2. *http2-server.cpp `server.handle` -> `oai::otel::traced_handle` (server span, ended by response::on_close)
                       and `oai::otel::request_scope` as first statement of every `request.on_data` callback
  3. main.cpp          oai::otel::init("oai-<nf>") after the logger, oai::otel::shutdown() before exit(0)
  4. CMake             link_libraries(oai_otel)   (liboai_otel.so wraps the OpenTelemetry C++ SDK)
  5. AMF + SMF ITTI    itti_msg carries the traceparent; captured in send_msg, attached in receive_msg/poll_msg
  6. SMF PFCP          `pfcp.session_establishment` client span (pfcp.cpp / smf_n4.cpp)

Every transformation must match EXACTLY once, otherwise the script aborts: a source tree that differs from
v2.2.1 is never patched silently. Running it twice is a no-op (marker `oai-otel:`).

usage: apply_oai_otel.py --nf amf|smf|ausf|udm|udr|nrf --src <nf source dir> [--check]
"""
import argparse
import os
import re
import sys

MARK = 'oai-otel:'
NFS = {
    #        common http dir                exe dir (main.cpp + CMake)  http2 server file                 itti  pfcp
    'amf': ('src/common-src/http', 'src/oai-amf', 'src/sbi/amf_http2_server.cpp', True, False),
    'smf': ('src/oai-cn5g-common-src/http', 'src/oai_smf', 'src/api-server/smf-http2-server.cpp', True, True),
    'ausf': ('src/common-src/http', 'src/oai_ausf', 'src/api_server/ausf_http2-server.cpp', False, False),
    'udm': ('src/common-src/http', 'src/oai_udm', 'src/api_server/udm-http2-server.cpp', False, False),
    'udr': ('src/common-src/http', 'src/oai_udr', 'src/api_server/udr-http2-server.cpp', False, False),
    'nrf': ('src/common-src/http', 'src/oai-nrf', 'src/api-server/nrf-http2-server.cpp', False, False),
}


class PatchError(Exception):
    pass


def read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def write(path, text):
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


def sub_once(text, pattern, repl, what, flags=0):
    new, n = re.subn(pattern, repl, text, flags=flags)
    if n != 1:
        raise PatchError('%s: expected exactly 1 match, found %d' % (what, n))
    return new


def add_first_include(text, include_line):
    """Insert an #include before the first #include of the file."""
    m = re.search(r'^#include ', text, flags=re.M)
    if not m:
        raise PatchError('no #include found')
    return text[:m.start()] + include_line + '\n' + text[m.start():]


def patched(path):
    return MARK in read(path)


# ------------------------------------------------------------------------------------------------
def patch_http_client(src, http_dir):
    hpp = os.path.join(src, http_dir, 'http_client.hpp')
    cpp = os.path.join(src, http_dir, 'http_client.cpp')
    if patched(cpp):
        return
    t = read(hpp)
    t = sub_once(
        t, r'(  oai::logger::printf_logger m_sbi_logger;\n)',
        '  // oai-otel: the original send_http_request() body; send_http_request() adds the client span\n'
        '  response send_http_request_impl(const method_e& method, const request& request);\n\n\\1',
        'http_client.hpp private section')
    write(hpp, t)

    t = read(cpp)
    t = sub_once(t, r'#include "http_client.hpp"\n',
                 '#include "http_client.hpp"\n#include "oai_otel_api.hpp"  // oai-otel:\n', 'http_client.cpp include')
    wrapper = '''//---------------------------------------------------------------------------------------------
// oai-otel: every SBI request of the NF goes through here. A client span is started in the calling
// thread (its parent is the active span of that thread: the server span of the request being served,
// or the context carried by the ITTI message being processed) and the W3C traceparent / tracestate /
// baggage headers are added to the outgoing request.
response http_client::send_http_request(
    const method_e& method, const request& request) {
  if (!oai::otel::enabled()) {
    return send_http_request_impl(method, request);
  }
  std::map<std::string, std::string> otel_headers;
  auto otel_span = oai::otel::client_begin(
      method_to_string(method), request.uri, otel_headers);
  oai::http::request traced_request = request;
  for (const auto& h : otel_headers) {
    traced_request.headers[h.first] = h.second;
  }
  response resp = {};
  try {
    resp = send_http_request_impl(method, traced_request);
  } catch (...) {
    oai::otel::client_end(otel_span, 0, "exception while sending the request");
    throw;
  }
  oai::otel::client_end(
      otel_span, resp.status_code,
      resp.status_code <= 0 ? "no HTTP response" : "");
  return resp;
}

//---------------------------------------------------------------------------------------------
response http_client::send_http_request_impl(
    const method_e& method, const request& request) {'''
    # the wrapper block starts with its own "//----" separator: consume the one of the original definition
    t = sub_once(
        t, r'(?:^//-+\n)?response http_client::send_http_request\(\n    const method_e& method, const request& request\) \{',
        lambda m: wrapper, 'http_client.cpp send_http_request definition', flags=re.M)
    write(cpp, t)


def patch_http2_server(src, server_file):
    path = os.path.join(src, server_file)
    if patched(path):
        return
    t = read(path)
    t = add_first_include(t, '#include "oai_otel_nghttp2.hpp"  // oai-otel:')
    count_handle = len(re.findall(r'^  server\.handle\(\n', t, flags=re.M))
    if count_handle == 0:
        raise PatchError('%s: no server.handle( found' % server_file)
    t = re.sub(r'^  server\.handle\(\n', '  oai::otel::traced_handle(\n      server,\n', t, flags=re.M)
    # first statement of every on_data callback
    pattern = re.compile(
        r'^(?P<ind> *)request\.on_data\(\[&\]\(const uint8_t\* data, std::size_t len\) \{\n', flags=re.M)
    n_on_data = len(pattern.findall(t))
    if n_on_data != count_handle:
        raise PatchError('%s: %d server.handle but %d request.on_data' % (server_file, count_handle, n_on_data))
    t = pattern.sub(
        lambda m: m.group(0) + m.group('ind') + '  oai::otel::request_scope otel_scope(request);\n', t)
    write(path, t)
    return count_handle


def patch_main(src, exe_dir, nf):
    path = os.path.join(src, exe_dir, 'main.cpp')
    if patched(path):
        return
    t = read(path)
    t = add_first_include(t, '#include "oai_otel_api.hpp"  // oai-otel:')
    t = sub_once(
        t, r'(  Logger::init\("[A-Za-z]+", Options::getlogStdout\(\), Options::getlogRotFilelog\(\)\);\n)',
        r'\1  // oai-otel: TracerProvider + OTLP exporter (OTEL_* environment); never fatal for the NF\n'
        r'  oai::otel::init("oai-' + nf + '");\n', 'main.cpp Logger::init')
    t = sub_once(
        t, r'\n  exit\(0\);\n\}\n',
        '\n  oai::otel::shutdown();  // oai-otel: flush pending spans before leaving\n  exit(0);\n}\n',
        'main.cpp exit(0)')
    write(path, t)


def patch_cmake(src, exe_dir):
    path = os.path.join(src, exe_dir, 'CMakeLists.txt')
    if patched(path):
        return
    t = read(path)
    t = sub_once(
        t, r'find_package\(cpr REQUIRED\)\n',
        'find_package(cpr REQUIRED)\n\n# oai-otel: OpenTelemetry tracing (liboai_otel.so wraps the OpenTelemetry C++ SDK)\n'
        'link_libraries(oai_otel)\n', 'CMakeLists find_package(cpr)')
    write(path, t)


def patch_itti(src):
    hpp = os.path.join(src, 'src/itti/itti_msg.hpp')
    cpp = os.path.join(src, 'src/itti/itti_msg.cpp')
    itti = os.path.join(src, 'src/itti/itti.cpp')
    if patched(hpp):
        return
    t = read(hpp)
    if '#include <string>' not in t:
        t = add_first_include(t, '#include <string>')
    t = sub_once(t, r'(class itti_msg \{.*?  itti_msg_type_t msg_type;\n)(\};)',
                 lambda m: m.group(1) + '  // oai-otel: W3C traceparent of the sender, so that the receiving task continues its trace\n'
                 '  std::string otel_traceparent;\n' + m.group(2), 'itti_msg class body', flags=re.S)
    t = sub_once(t, r'(    std::swap\(msg_type, other\.msg_type\);\n)',
                 r'\1    std::swap(otel_traceparent, other.otel_traceparent);\n', 'itti_msg operator=')
    write(hpp, t)

    t = read(cpp)
    t = sub_once(t, r'(      destination\(i\.destination\))\{\};',
                 r'\1,\n      otel_traceparent(i.otel_traceparent){};', 'itti_msg copy constructor')
    write(cpp, t)

    t = read(itti)
    t = add_first_include(t, '#include "oai_otel_api.hpp"  // oai-otel:')
    t = sub_once(t, r'int itti_mw::send_msg\(std::shared_ptr<itti_msg> message\) \{\n',
                 'int itti_mw::send_msg(std::shared_ptr<itti_msg> message) {\n'
                 '  // oai-otel: the message carries the trace context of the thread that sends it\n'
                 '  if (message->otel_traceparent.empty()) {\n'
                 '    message->otel_traceparent = oai::otel::current_traceparent();\n'
                 '  }\n', 'itti send_msg')
    # receive_msg / poll_msg: drop the previous message context, attach the one of the message returned
    for fn in ('receive_msg', 'poll_msg'):
        t = sub_once(
            t, r'(std::shared_ptr<itti_msg> itti_mw::%s\(task_id_t task_id\) \{\n)' % fn,
            r'\1  oai::otel::thread_context_set(std::string());  // oai-otel: no context leaks between messages\n',
            'itti %s start' % fn)
        t = sub_once(
            t, r'(std::shared_ptr<itti_msg> itti_mw::%s\(task_id_t task_id\) \{\n.*?)'
               r'(?P<ind> +)(itti_task_ctxts\[task_id\]->msg_queue\.pop\(\);\n)((?P=ind)return msg;\n)' % fn,
            lambda m: m.group(1) + m.group('ind') + m.group(3) + m.group('ind') +
            'oai::otel::thread_context_set(msg->otel_traceparent);  // oai-otel:\n' + m.group(4),
            'itti %s return' % fn, flags=re.S)
    write(itti, t)


def patch_smf_pfcp(src):
    pfcp = os.path.join(src, 'src/pfcp/pfcp.cpp')
    n4 = os.path.join(src, 'src/smf_app/smf_n4.cpp')
    if not patched(pfcp):
        t = read(pfcp)
        t = add_first_include(t, '#include "oai_otel_api.hpp"  // oai-otel:')
        # PFCP client span: started when the establishment request is sent (parent = context of the
        # TASK_SMF_N4 thread, i.e. the SM-context-create server span carried by the ITTI message)
        t = sub_once(
            t, r'(const pfcp_session_establishment_request& pfcp_ies,\n    const task_id_t& task_id, const uint64_t trxn_id\) \{\n.*?)'
               r'(\n  udp_s_allocated\.async_send_to\()',
            lambda m: m.group(1) + '\n  // oai-otel: PFCP client span (pfcp.session_establishment); ended in smf_n4 when the response arrives\n'
            '  oai::otel::pfcp_transaction_begin(\n      msg.get_sequence_number(), "session_establishment", dest.toString());'
            + m.group(2), 'pfcp session establishment send_request', flags=re.S)
        t = sub_once(
            t, r'(        // abort procedure\n)(        notify_ul_error\()',
            lambda m: m.group(1) + '        oai::otel::pfcp_transaction_end(  // oai-otel:\n'
            '            it_proc->first, "error", "PFCP peer not responding");\n' + m.group(2),
            'pfcp retransmission abort')
        write(pfcp, t)
    if not patched(n4):
        t = read(n4)
        t = add_first_include(t, '#include "oai_otel_api.hpp"  // oai-otel:')
        t = sub_once(
            t, r'(void smf_n4::handle_receive_session_establishment_response\(\n.*?'
               r'  handle_receive_message_cb\(msg, remote_endpoint, TASK_SMF_N4, error, trxn_id\);\n)',
            lambda m: m.group(1) +
            '  // oai-otel: end the PFCP client span with the PFCP Cause and continue in the trace of the caller\n'
            '  // (this is the UDP receive thread: it has no ambient context of its own)\n'
            '  std::string otel_parent;\n'
            '  if (!error) {\n'
            '    const bool otel_accepted =\n'
            '        msg_ies_container.cause.first &&\n'
            '        msg_ies_container.cause.second.cause_value ==\n'
            '            pfcp::CAUSE_VALUE_REQUEST_ACCEPTED;\n'
            '    otel_parent = oai::otel::pfcp_transaction_end(\n'
            '        msg.get_sequence_number(), otel_accepted ? "accepted" : "rejected",\n'
            '        otel_accepted ? "" :\n'
            '                        "PFCP cause " + std::to_string(msg_ies_container.cause.second.cause_value));\n'
            '  }\n'
            '  oai::otel::remote_scope otel_scope(otel_parent);\n',
            'smf_n4 establishment response', flags=re.S)
        write(n4, t)


def check(src, nf):
    """Verify every expected marker is present (used by --check and by the build script)."""
    http_dir, exe_dir, server_file, has_itti, has_pfcp = NFS[nf]
    need = [(os.path.join(http_dir, 'http_client.cpp'), 'oai::otel::client_begin'),
            (server_file, 'oai::otel::traced_handle'), (server_file, 'oai::otel::request_scope'),
            (os.path.join(exe_dir, 'main.cpp'), 'oai::otel::init("oai-%s")' % nf),
            (os.path.join(exe_dir, 'CMakeLists.txt'), 'link_libraries(oai_otel)')]
    if has_itti:
        need += [('src/itti/itti.cpp', 'thread_context_set'), ('src/itti/itti_msg.hpp', 'otel_traceparent')]
    if has_pfcp:
        need += [('src/pfcp/pfcp.cpp', 'pfcp_transaction_begin'), ('src/smf_app/smf_n4.cpp', 'pfcp_transaction_end')]
    missing = [(f, s) for f, s in need if s not in read(os.path.join(src, f))]
    return missing


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--nf', required=True, choices=sorted(NFS))
    ap.add_argument('--src', required=True)
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()
    http_dir, exe_dir, server_file, has_itti, has_pfcp = NFS[a.nf]
    try:
        if not a.check:
            patch_http_client(a.src, http_dir)
            handles = patch_http2_server(a.src, server_file)
            patch_main(a.src, exe_dir, a.nf)
            patch_cmake(a.src, exe_dir)
            if has_itti:
                patch_itti(a.src)
            if has_pfcp:
                patch_smf_pfcp(a.src)
            if handles:
                print('%s: %d server.handle sites traced' % (a.nf, handles))
        missing = check(a.src, a.nf)
        if missing:
            raise PatchError('missing after patch: %s' % missing)
    except (PatchError, OSError) as exc:
        print('PATCH FAILED (%s): %s' % (a.nf, exc), file=sys.stderr)
        return 1
    print('%s: instrumentation present' % a.nf)
    return 0


if __name__ == '__main__':
    sys.exit(main())
