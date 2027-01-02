package store

import "golang.org/x/sys/unix"

// swap exchanges two paths in one step: nobody ever finds either missing.
func swap(a, b string) error { return unix.RenamexNp(a, b, unix.RENAME_SWAP) }
