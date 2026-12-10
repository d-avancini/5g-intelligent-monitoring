// Package otelbootstrap provides the shared OpenTelemetry bootstrap used by
// the free5GC network functions: an explicit TracerProvider (never installed
// as the global provider), W3C propagation, a Gin middleware and instrumented
// HTTP/2 clients for the OpenAPI consumers.
package otelbootstrap

import (
	"context"
	"fmt"
	"os"

	"github.com/gin-gonic/gin"
	"go.opentelemetry.io/contrib/instrumentation/github.com/gin-gonic/gin/otelgin"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	semconv "go.opentelemetry.io/otel/semconv/v1.24.0"
)

// Telemetry owns the TracerProvider and propagator of one network function.
type Telemetry struct {
	serviceName string
	provider    *sdktrace.TracerProvider
	propagator  propagation.TextMapPropagator
}

// New creates the telemetry of a network function. The service name is read
// from OTEL_SERVICE_NAME and falls back to defaultServiceName. The OTLP/HTTP
// exporter is configured through the standard OTEL_EXPORTER_OTLP_* variables.
func New(ctx context.Context, defaultServiceName string) (*Telemetry, error) {
	serviceName := os.Getenv("OTEL_SERVICE_NAME")
	if serviceName == "" {
		serviceName = defaultServiceName
	}

	exporter, err := otlptracehttp.New(ctx)
	if err != nil {
		return nil, fmt.Errorf("create OTLP trace exporter for %s: %w", serviceName, err)
	}

	// OTEL_RESOURCE_ATTRIBUTES (e.g. core=free5gc, set by the Helm post-render) is read first; service.name and
	// the SDK language below are explicit and always win over the environment.
	res, err := resource.New(ctx,
		resource.WithFromEnv(),
		resource.WithAttributes(semconv.ServiceName(serviceName), attribute.String("telemetry.sdk.language", "go")),
	)
	if err != nil {
		return nil, fmt.Errorf("create OpenTelemetry resource for %s: %w", serviceName, err)
	}

	provider := sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(exporter),
		sdktrace.WithResource(res),
		sdktrace.WithSampler(sdktrace.AlwaysSample()),
	)
	propagator := propagation.NewCompositeTextMapPropagator(propagation.TraceContext{}, propagation.Baggage{})
	otel.SetTextMapPropagator(propagator)

	return &Telemetry{serviceName: serviceName, provider: provider, propagator: propagator}, nil
}

// ServiceName returns the effective service.name.
func (t *Telemetry) ServiceName() string { return t.serviceName }

// TracerProvider returns the explicit provider of this network function.
func (t *Telemetry) TracerProvider() *sdktrace.TracerProvider { return t.provider }

// Propagator returns the W3C propagator.
func (t *Telemetry) Propagator() propagation.TextMapPropagator { return t.propagator }

// GinMiddleware creates one server span per inbound SBI request.
func (t *Telemetry) GinMiddleware() gin.HandlerFunc {
	return otelgin.Middleware(t.serviceName,
		otelgin.WithTracerProvider(t.provider),
		otelgin.WithPropagators(t.propagator),
	)
}

// Shutdown flushes pending spans and stops the provider.
func (t *Telemetry) Shutdown(ctx context.Context) error {
	if t == nil || t.provider == nil {
		return nil
	}
	return t.provider.Shutdown(ctx)
}
