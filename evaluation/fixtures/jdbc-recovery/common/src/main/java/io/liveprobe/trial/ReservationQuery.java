package io.liveprobe.trial;

import java.sql.SQLException;
import javax.sql.DataSource;
import org.springframework.stereotype.Component;

@Component
final class ReservationQuery {
    private final DataSource source;

    ReservationQuery(DataSource source) {
        this.source = source;
    }

    int available(String sku, String channel) throws SQLException {
        return ReservationRows.read(source, sku);
    }
}
