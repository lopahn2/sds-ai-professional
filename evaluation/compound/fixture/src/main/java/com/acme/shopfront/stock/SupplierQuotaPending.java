package com.acme.shopfront.stock;

final class SupplierQuotaPending extends Exception {
    SupplierQuotaPending(String sku) {
        super("Supplier quota pending for " + sku);
    }
}
