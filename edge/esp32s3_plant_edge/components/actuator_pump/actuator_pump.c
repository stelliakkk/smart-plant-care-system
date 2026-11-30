#include "actuator_pump.h"
#include "pwm_output.h"

static pwm_output_t output = {.gpio = 9, .timer = LEDC_TIMER_0, .channel = LEDC_CHANNEL_0};

esp_err_t actuator_pump_init(void)
{
    return pwm_output_init(&output);
}

esp_err_t actuator_pump_set_duty_percent(uint8_t percent)
{
    return pwm_output_set(&output, percent);
}

esp_err_t actuator_pump_stop(void)
{
    return pwm_output_set(&output, 0);
}
