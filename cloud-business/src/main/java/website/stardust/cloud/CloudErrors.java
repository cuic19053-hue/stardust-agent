package website.stardust.cloud;

import java.util.Map;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.server.ResponseStatusException;

@RestControllerAdvice
class CloudErrors {
    @ExceptionHandler(ResponseStatusException.class)
    ResponseEntity<Map<String,String>> known(ResponseStatusException error) {
        String detail = error.getReason();
        return ResponseEntity.status(error.getStatusCode()).body(Map.of("detail", detail == null ? "服务请求失败" : detail));
    }
}
