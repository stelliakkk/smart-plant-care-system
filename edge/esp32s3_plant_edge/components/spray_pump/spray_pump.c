#include "spray_pump.h"
#include "pwm_output.h"

static pwm_output_t output = {.gpio = 13, .timer = LEDC_TIMER_2, .channel = LEDC_CHANNEL_2};

esp_err_t spray_pump_init(void)
{
    return pwm_output_init(&output);
}

esp_err_t spray_pump_set_duty_percent(uint8_t percent)
{
    return pwm_output_set(&output, percent);
}

esp_err_t spray_pump_stop(void)
{
    return pwm_output_set(&output, 0);
}
