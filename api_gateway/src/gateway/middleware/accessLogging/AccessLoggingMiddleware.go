package accessLogging

import (
	"context"
	"time"

	"github.com/gin-gonic/gin"
	"transcriber-api-gateway/src/database"
	"transcriber-api-gateway/src/gateway/middleware/authorization"
)

type AccessLoggingMiddleware struct {
	repository *database.AccessLogRepository
	logger     interface {
		Printf(format string, v ...interface{})
	}
}

type responseWriter struct {
	gin.ResponseWriter
	statusCode *int
}

func (w *responseWriter) WriteHeader(code int) {
	*w.statusCode = code
	w.ResponseWriter.WriteHeader(code)
}

func NewAccessLoggingMiddleware(
	repository *database.AccessLogRepository,
	logger interface {
		Printf(format string, v ...interface{})
	},
) *AccessLoggingMiddleware {
	return &AccessLoggingMiddleware{
		repository: repository,
		logger:     logger,
	}
}

func (m *AccessLoggingMiddleware) Handler(action string) gin.HandlerFunc {
	return func(c *gin.Context) {
		wrapper := &responseWriter{
			ResponseWriter: c.Writer,
			statusCode:     new(int),
		}
		*wrapper.statusCode = 200
		c.Writer = wrapper

		// Данные запроса снимаются синхронно: после ответа Gin возвращает Context в пул и переиспользует его
		ip := c.ClientIP()
		userAgent := c.GetHeader("User-Agent")
		requestPath := c.Request.URL.Path
		requestMethod := c.Request.Method

		c.Next()

		var userIDPtr *string
		userID := authorization.GetUserIDFromContext(c)
		if userID != "" {
			userIDPtr = &userID
		}

		var tokenIDPtr *string
		var usernamePtr *string
		claims := authorization.GetClaimsFromContext(c)
		if claims != nil {
			if claims.ID != "" {
				tokenIDPtr = &claims.ID
			}
			if claims.PreferredUsername != "" {
				usernamePtr = &claims.PreferredUsername
			}
		}

		var userAgentPtr *string
		if userAgent != "" {
			userAgentPtr = &userAgent
		}

		statusCode := *wrapper.statusCode

		go func() {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()

			_, err := m.repository.CreateAccessLog(
				ctx,
				userIDPtr,
				tokenIDPtr,
				usernamePtr,
				action,
				ip,
				userAgentPtr,
				&statusCode,
				requestPath,
				requestMethod,
			)

			if err != nil {
				m.logger.Printf("Failed to create access log: %v", err)
			}
		}()
	}
}
