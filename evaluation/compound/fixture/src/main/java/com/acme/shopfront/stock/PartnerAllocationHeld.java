package com.acme.shopfront.stock;

public class PartnerAllocationHeld extends RuntimeException {
    public PartnerAllocationHeld(String sku) {
        super("partner allocation on hold for " + sku);
    }
}
