package gitpush

import (
	"archive/tar"
	"bytes"
	"context"
	"fmt"
	"io"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/tarball"
)

// ImageResult says what was pushed.
type ImageResult struct {
	Source     string `json:"source"`
	Target     string `json:"target"`
	Digest     string `json:"digest"`
	AddedLayer bool   `json:"added_layer"`
	LayerFiles int    `json:"layer_files,omitempty"`
}

// Registry pushes images. Auth is used for any registry whose host matches
// AuthHost (ghcr.io); other registries are read anonymously.
type Registry struct {
	AuthHost string
	User     string
	Token    string
	Insecure bool // plain HTTP, for tests only
}

func (r *Registry) opts(ctx context.Context, ref name.Reference) []remote.Option {
	o := []remote.Option{remote.WithContext(ctx),
		remote.WithPlatform(v1.Platform{OS: "linux", Architecture: "amd64"})}
	if r.Token != "" && ref.Context().RegistryStr() == r.AuthHost {
		o = append(o, remote.WithAuth(&authn.Basic{Username: r.User, Password: r.Token}))
	}
	return o
}

func (r *Registry) parse(s string) (name.Reference, error) {
	if r.Insecure {
		return name.ParseReference(s, name.Insecure)
	}
	return name.ParseReference(s)
}

// Push copies source to target. With files, it first appends one layer that
// holds them (paths as given, e.g. src/test), so the pushed image carries the
// change. All of it happens in memory; blobs stream from one registry to the
// other and nothing is written to the container's filesystem.
func (r *Registry) Push(ctx context.Context, source, target string, files []File) (*ImageResult, error) {
	src, err := r.parse(source)
	if err != nil {
		return nil, fmt.Errorf("source image %q: %w", source, err)
	}
	dst, err := r.parse(target)
	if err != nil {
		return nil, fmt.Errorf("target image %q: %w", target, err)
	}
	img, err := remote.Image(src, r.opts(ctx, src)...)
	if err != nil {
		return nil, fmt.Errorf("pull %s: %w", source, err)
	}
	if len(files) > 0 {
		layer, err := memLayer(files)
		if err != nil {
			return nil, err
		}
		if img, err = mutate.Append(img, mutate.Addendum{Layer: layer,
			History: v1.History{CreatedBy: "checkoutservice-agent /ui push", Created: v1.Time{Time: time.Now()}}}); err != nil {
			return nil, fmt.Errorf("add layer: %w", err)
		}
	}
	if err := remote.Write(dst, img, r.opts(ctx, dst)...); err != nil {
		return nil, fmt.Errorf("push %s: %w", target, err)
	}
	d, err := img.Digest()
	if err != nil {
		return nil, err
	}
	return &ImageResult{Source: source, Target: target, Digest: d.String(),
		AddedLayer: len(files) > 0, LayerFiles: len(files)}, nil
}

// memLayer builds an uncompressed tar of files in a byte slice.
func memLayer(files []File) (v1.Layer, error) {
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	now := time.Now()
	dirs := map[string]bool{}
	for _, f := range files {
		// parent directories, so the layer unpacks cleanly
		for i := 0; i < len(f.Path); i++ {
			if f.Path[i] == '/' && !dirs[f.Path[:i]] {
				dirs[f.Path[:i]] = true
				if err := tw.WriteHeader(&tar.Header{Typeflag: tar.TypeDir, Name: f.Path[:i+1],
					Mode: 0o755, ModTime: now}); err != nil {
					return nil, err
				}
			}
		}
		if err := tw.WriteHeader(&tar.Header{Typeflag: tar.TypeReg, Name: f.Path,
			Mode: 0o644, Size: int64(len(f.Content)), ModTime: now}); err != nil {
			return nil, err
		}
		if _, err := tw.Write([]byte(f.Content)); err != nil {
			return nil, err
		}
	}
	if err := tw.Close(); err != nil {
		return nil, err
	}
	b := buf.Bytes()
	return tarball.LayerFromOpener(func() (io.ReadCloser, error) {
		return io.NopCloser(bytes.NewReader(b)), nil
	})
}
