// Справочная реализация обработчика GET /api/async/job/{job_id} на Go (gin + go-redis + pgx).
// Логика: JWT (декодирование + роль transcriber) -> UUID-проверка -> Redis GET -> SELECT -> JSON -> асинхронный INSERT в аудит.
package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const selectSQL = `select status, mode, error_message from jobs.transcription_jobs where id = $1`

const insertSQL = `insert into audit.access_logs
	(user_id, token_id, username, action, ip_address, user_agent, status_code, request_path, request_method)
	values ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9)`

type claims struct {
	Sub    string   `json:"sub"`
	Jti    string   `json:"jti"`
	Name   string   `json:"preferred_username"`
	Realm  struct {
		Roles []string `json:"roles"`
	} `json:"realm_access"`
}

func decodeClaims(token string) (*claims, bool) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return nil, false
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return nil, false
	}
	var c claims
	if json.Unmarshal(raw, &c) != nil {
		return nil, false
	}
	return &c, true
}

func hasRole(c *claims, role string) bool {
	for _, r := range c.Realm.Roles {
		if r == role {
			return true
		}
	}
	return false
}

func str(p *string) any {
	if p == nil {
		return nil
	}
	return *p
}

func main() {
	ctx := context.Background()

	cfg, err := pgxpool.ParseConfig("postgres://" + os.Getenv("PG_USER") + ":" + os.Getenv("PG_PASSWORD") +
		"@" + os.Getenv("PG_HOST") + ":" + os.Getenv("PG_PORT") + "/" + os.Getenv("PG_DB"))
	if err != nil {
		panic(err)
	}
	cfg.MaxConns = 16
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		panic(err)
	}

	rdb := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_HOST") + ":" + os.Getenv("REDIS_PORT")})

	logAccess := func(c *claims, ip, ua string, status int, path, method string) {
		var sub, jti, name *string
		if _, err := uuid.Parse(c.Sub); err == nil {
			sub = &c.Sub
		}
		if _, err := uuid.Parse(c.Jti); err == nil {
			jti = &c.Jti
		}
		if c.Name != "" {
			name = &c.Name
		}
		var uap *string
		if ua != "" {
			uap = &ua
		}
		go func() {
			lctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if _, err := pool.Exec(lctx, insertSQL, sub, jti, name, "api.access", ip, uap, status, path, method); err != nil {
				os.Stderr.WriteString("access log: " + err.Error() + "\n")
			}
		}()
	}

	gin.SetMode(gin.ReleaseMode)
	r := gin.New()
	r.GET("/api/async/job/:job_id", func(c *gin.Context) {
		jobID := c.Param("job_id")
		ip, ua, path, method := c.ClientIP(), c.GetHeader("User-Agent"), c.Request.URL.Path, c.Request.Method

		auth := c.GetHeader("Authorization")
		if !strings.HasPrefix(auth, "Bearer ") {
			c.JSON(http.StatusUnauthorized, gin.H{"error": "unauthorized", "message": "Authentication required"})
			return
		}
		cl, ok := decodeClaims(strings.TrimPrefix(auth, "Bearer "))
		if !ok {
			c.JSON(http.StatusUnauthorized, gin.H{"error": "unauthorized", "message": "Invalid or expired token"})
			return
		}
		if !hasRole(cl, "transcriber") {
			logAccess(cl, ip, ua, 403, path, method)
			c.JSON(http.StatusForbidden, gin.H{"error": "forbidden", "message": "Insufficient permissions", "required_role": "transcriber"})
			return
		}
		if _, err := uuid.Parse(jobID); err != nil {
			c.JSON(http.StatusBadRequest, gin.H{"error": true, "message": err.Error()})
			return
		}

		rctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
		cached, err := rdb.Get(rctx, "transcriber:async:"+jobID+":result_cache").Bytes()
		cancel()
		if err == nil {
			logAccess(cl, ip, ua, 200, path, method)
			c.Data(http.StatusOK, "application/json", cached)
			return
		}

		var status, mode string
		var errMsg *string
		err = pool.QueryRow(c.Request.Context(), selectSQL, jobID).Scan(&status, &mode, &errMsg)
		if err != nil {
			logAccess(cl, ip, ua, 404, path, method)
			c.JSON(http.StatusNotFound, gin.H{"error": true, "message": "row does not exists"})
			return
		}
		if mode != "async" {
			logAccess(cl, ip, ua, 404, path, method)
			c.JSON(http.StatusNotFound, gin.H{"error": true, "message": "Job is not found with provided ID"})
			return
		}

		logAccess(cl, ip, ua, 200, path, method)
		switch status {
		case "pending", "in_progress":
			c.JSON(http.StatusOK, gin.H{"job_id": jobID, "status": status, "error": false})
		case "failed":
			c.JSON(http.StatusOK, gin.H{"job_id": jobID, "status": status, "error": true, "message": str(errMsg)})
		default:
			c.JSON(http.StatusNotImplemented, gin.H{"error": true, "message": "result download is not implemented in the reference"})
		}
	})

	if err := r.Run(":8080"); err != nil {
		panic(err)
	}
}
