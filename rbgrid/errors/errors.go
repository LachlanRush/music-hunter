// Package errors stands in for github.com/cockroachdb/errors, which DEADBEA7 uses only to make and wrap errors: the
// real one brings in Sentry's reporting client, and with it Go's networking code. With this instead, the built program
// has no networking code at all (build.py checks).
package errors

import (
	"errors"
	"fmt"
)

func New(msg string) error                  { return errors.New(msg) }
func Newf(format string, args ...any) error { return fmt.Errorf(format, args...) }
func Is(err, target error) bool             { return errors.Is(err, target) }
func Join(errs ...error) error              { return errors.Join(errs...) }

func Wrap(err error, msg string) error {
	if err == nil {
		return nil
	}
	return fmt.Errorf("%s: %w", msg, err)
}

func Wrapf(err error, format string, args ...any) error {
	return Wrap(err, fmt.Sprintf(format, args...))
}

type marked struct{ err, mark error }

func (m marked) Error() string   { return m.err.Error() }
func (m marked) Unwrap() []error { return []error{m.err, m.mark} }

// Mark makes err count as mark for Is, its text unchanged.
func Mark(err, mark error) error {
	if err == nil {
		return nil
	}
	return marked{err, mark}
}

type combined struct{ err, other error }

func (c combined) Error() string { return c.err.Error() + " (then: " + c.other.Error() + ")" }
func (c combined) Unwrap() error { return c.err }

func CombineErrors(err, other error) error {
	if err == nil {
		return other
	}
	if other == nil {
		return err
	}
	return combined{err, other}
}
