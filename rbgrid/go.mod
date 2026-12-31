module rbgrid

go 1.27.3

require github.com/DEADBA5E/DEADBEA7 v0.0.0

require (
	github.com/cockroachdb/errors v1.14.0 // indirect
	github.com/icza/bitio v1.1.0 // indirect
	github.com/mewkiz/flac v1.0.14 // indirect
	github.com/mewkiz/pkg v0.0.0-20250417130911-3f050ff8c56d // indirect
	github.com/mewpkg/term v0.0.0-20241026122259-37a80af23985 // indirect
	golang.org/x/sys v0.51.0 // indirect
)

replace (
	github.com/DEADBA5E/DEADBEA7 => ./src
	github.com/cockroachdb/errors => ./errors
)
