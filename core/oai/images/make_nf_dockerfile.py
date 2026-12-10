#!/usr/bin/env python3
"""Derives the OpenTelemetry-enabled Dockerfile of an OAI CN5G v2.2.1 NF from the upstream one.

The upstream three-stage Dockerfile (base -> builder -> target) is kept as is; only these lines are added:
  * builder stage : liboai_otel.so + headers from the `oai-otel-lib` image (core/oai/images/otel/Dockerfile.lib)
  * target  stage : liboai_otel.so and libprotobuf.so.23 (its only extra shared dependency)
  * labels        : traceability of the instrumented image
The base stage (the slow dependency build) is untouched, so Docker's layer cache is reused between rebuilds.

usage: make_nf_dockerfile.py <nf> <upstream Dockerfile> <output Dockerfile>
"""
import re
import sys

LIB_IMAGE = 'oai-otel-lib:1.0.0'


def derive(nf, text):
    def once(pattern, repl, what, flags=re.M):
        nonlocal text
        text, n = re.subn(pattern, repl, text, flags=flags)
        if n != 1:
            raise SystemExit('Dockerfile.%s.ubuntu: %s: expected 1 match, found %d' % (nf, what, n))

    once(r'^(FROM oai-%s-base AS oai-%s-builder\n)' % (nf, nf),
         lambda m: m.group(1) +
         '# oai-otel: OpenTelemetry C++ SDK wrapper (library, its libprotobuf and headers) needed to compile/link the NF\n'
         'COPY --from=%s /opt/oai-otel/include/ /usr/local/include/\n'
         'COPY --from=%s /opt/oai-otel/lib/ /usr/local/lib/\n'
         'RUN ldconfig\n\n' % (LIB_IMAGE, LIB_IMAGE), 'builder stage')
    once(r'^(RUN ldconfig && \\\n)',
         lambda m: ('# oai-otel: liboai_otel.so statically embeds the OpenTelemetry C++ SDK; libprotobuf.so.23 is its only\n'
                    '# extra shared dependency (the other ones, libcurl/libssl/libstdc++, are already needed by the NF)\n'
                    'COPY --from=%s /opt/oai-otel/lib/ /usr/local/lib/\n\n' % LIB_IMAGE) + m.group(1),
         'target ldconfig')
    text = text.rstrip('\n') + ('\n\nLABEL lab.tracing="opentelemetry-cpp-1.16.1" '
                                'lab.tracing.wrapper="oai-otel-lib-1.0.0" lab.oai.nf="%s" lab.oai.version="v2.2.1"\n' % nf)
    return text


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    nf, src, dst = sys.argv[1:]
    with open(src, encoding='utf-8') as fh:
        out = derive(nf, fh.read())
    with open(dst, 'w', encoding='utf-8') as fh:
        fh.write(out)
    print('wrote', dst)
