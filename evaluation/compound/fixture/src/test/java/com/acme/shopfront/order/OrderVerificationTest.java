package com.acme.shopfront.order;

import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoMoreInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class OrderVerificationTest {
    @Test
    void reportsTheStockVerificationResultWithoutPlacingAnOrder() throws Exception {
        StockClient stock = mock(StockClient.class);
        when(stock.verify()).thenReturn(true, false);
        var mvc = MockMvcBuilders.standaloneSetup(new OrderController(stock)).build();

        mvc.perform(get("/api/orders/verify"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("ok"));
        mvc.perform(get("/api/orders/verify"))
                .andExpect(status().isServiceUnavailable());
        verify(stock, times(2)).verify();
        verifyNoMoreInteractions(stock);
    }
}
