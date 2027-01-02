// Build this loopback-only test server inside the pinned Runtime module.
package main

import (
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"

	"github.com/agent-matrix/matrix-runtime/api"
	"github.com/agent-matrix/matrix-runtime/internal/auth"
	"github.com/agent-matrix/matrix-runtime/internal/config"
	"github.com/agent-matrix/matrix-runtime/internal/store"
)

func main() {
	cfg := config.Defaults(config.ModeLocalDev)
	cfg.DataDir = os.Args[1]
	cfg.APIToken = auth.NewID("fixture_")
	db, err := store.Open(filepath.Join(cfg.DataDir, "fixture.db"))
	if err != nil {
		panic(err)
	}
	defer db.Close()
	server := httptest.NewServer(api.NewServer(cfg, nil, db).Handler())
	defer server.Close()
	fmt.Println(server.URL, cfg.APIToken)
	var done [1]byte
	_, _ = os.Stdin.Read(done[:])
}
