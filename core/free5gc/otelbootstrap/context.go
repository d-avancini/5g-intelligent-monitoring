package otelbootstrap

import (
	"context"

	"github.com/gin-gonic/gin"
	"go.opentelemetry.io/otel/baggage"
	"go.opentelemetry.io/otel/trace"
)

// valueOverlayContext takes cancellation, deadline and (span/baggage) values
// from the embedded parent context, but answers Value() lookups first from the
// values context.
type valueOverlayContext struct {
	context.Context
	values context.Context
}

func (c valueOverlayContext) Value(key any) any {
	if value := c.values.Value(key); value != nil {
		return value
	}
	return c.Context.Value(key)
}

// ContextWithParentTrace merges two contexts: application/OAuth values come
// from base (e.g. a token context built by GetTokenCtx), while the active
// span, baggage, deadline and cancellation come from parent (e.g. the inbound
// request context). Nil contexts are handled safely.
func ContextWithParentTrace(base, parent context.Context) context.Context {
	if base == nil {
		base = context.Background()
	}
	if parent == nil {
		return base
	}
	return valueOverlayContext{Context: parent, values: base}
}

// RequestContext returns the request context of a Gin context, or nil when the
// Gin context or its request is missing (e.g. in unit tests that build bare contexts).
func RequestContext(c *gin.Context) context.Context {
	if c == nil || c.Request == nil {
		return nil
	}
	return c.Request.Context()
}

// DetachedTraceContext returns a context for asynchronous work that outlives
// the request: it keeps only the parent span (and therefore its TracerProvider)
// and the baggage of parent, and drops cancellation, deadline and every other
// request-scoped value. When parent carries no valid span the result is a plain
// background context, so no unrelated root trace is created downstream.
func DetachedTraceContext(parent context.Context) context.Context {
	if parent == nil {
		return context.Background()
	}
	span := trace.SpanFromContext(parent)
	if !span.SpanContext().IsValid() {
		return context.Background()
	}
	ctx := trace.ContextWithSpan(context.Background(), span)
	return baggage.ContextWithBaggage(ctx, baggage.FromContext(parent))
}
