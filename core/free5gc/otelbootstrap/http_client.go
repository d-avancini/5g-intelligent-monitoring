package otelbootstrap

import (
	"context"
	"crypto/tls"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"time"

	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"golang.org/x/net/http2"
)

const (
	requestTimeout  = 10 * time.Second
	readIdleTimeout = 1 * time.Second
	pingTimeout     = 1 * time.Second
)

// NewHTTP2Client returns an HTTP/2 client (h2c for http, TLS for https, like
// the OpenAPI default clients) whose transport is wrapped by otelhttp with the
// explicit provider and propagator, so that outbound calls create client spans
// and inject the traceparent header.
func (t *Telemetry) NewHTTP2Client(baseURL string) (*http.Client, error) {
	u, err := url.Parse(baseURL)
	if err != nil {
		return nil, fmt.Errorf("parse base URL %q: %w", baseURL, err)
	}

	var base http.RoundTripper
	switch u.Scheme {
	case "http":
		base = &http2.Transport{
			AllowHTTP: true,
			DialTLSContext: func(ctx context.Context, network, addr string, _ *tls.Config) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, network, addr)
			},
			ReadIdleTimeout: readIdleTimeout,
			PingTimeout:     pingTimeout,
		}
	case "https":
		base = &http2.Transport{
			TLSClientConfig: &tls.Config{InsecureSkipVerify: true}, // nolint:gosec // same as OpenAPI default client
			ReadIdleTimeout: readIdleTimeout,
			PingTimeout:     pingTimeout,
		}
	default:
		return nil, fmt.Errorf("unsupported URL scheme %q in %q", u.Scheme, baseURL)
	}

	return &http.Client{
		Transport: otelhttp.NewTransport(base,
			otelhttp.WithTracerProvider(t.provider),
			otelhttp.WithPropagators(t.propagator),
		),
		Timeout: requestTimeout,
	}, nil
}
